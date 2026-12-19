#!/usr/bin/env python3
"""codync-outreach-state: the state the tool keeps between turns.

One file per dispatched job, so two writers (the agent's MCP server and
the delivery timer) never lose each other's work, and so a job survives
the agent process that started it.  Beside it: the per-target lock that
keeps one bot from taking two jobs at once, and the room budget file.

What lives here is the STATE, and nothing else: no host call, and no
path of its own.  Every path is an argument and every argument is read
when the function is called - the caller (the MCP server) owns the
paths, so the same code works against a live home directory, against a
temporary one in a test, and against nothing at all.

UTF-8, no BOM, LF.
"""
import json
import os
import time


class ToolError(Exception):
    """A refusal the agent should read and act on."""


# The state of one job, and how far along it is.  The further along one
# wins when two writers merge their views of the same job file.  "aborted"
# is a terminal decision like "delivered": a dispatcher's explicit close
# must not be merged back down to "pending" by a writer that read the file
# a moment earlier.
STATE_RANK = {"pending": 0, "expired": 1, "delivered": 2, "aborted": 2}


# --- the state directory ------------------------------------------------------


def state_dir(state_root, pending_root):
    """The state directory, made if it is not there yet."""
    for path in (state_root, pending_root):
        try:
            os.makedirs(path, mode=0o750, exist_ok=True)
        except OSError as error:
            raise ToolError("the outreach state directory is not writable: %s" % error)
    return state_root


def write_json(path, payload, state_root, pending_root):
    """Write JSON atomically: a reader never sees half a file."""
    state_dir(state_root, pending_root)
    tmp = "%s.tmp.%d" % (path, os.getpid())
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
    os.replace(tmp, path)


def read_json(path, fallback):
    """Read JSON, or the fallback when it is missing or broken."""
    try:
        with open(path, encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return fallback


def order_path(order_id, pending_dir):
    """Where one dispatched job is filed."""
    return os.path.join(pending_dir, "%s.json" % order_id)


# --- the job file -------------------------------------------------------------


def merge_orders(current, incoming):
    """Two views of one job file: the further along one wins.

    The delivery timer and the agent's own `reach_status` both read a job,
    change it and write it back.  Whoever writes last would otherwise wipe
    the other's update - a job that was already delivered would go back to
    pending and be delivered a second time.

    The origin of the job and the fact that its brief was posted are kept
    the same way: the first writer that knew them wins.  A writer that
    read the file before the origin was written must not erase it.
    """
    if not isinstance(current, dict) or not current.get("id"):
        return incoming
    merged = dict(incoming)
    if STATE_RANK.get(current.get("state"), 0) > STATE_RANK.get(incoming.get("state"), 0):
        merged["state"] = current["state"]
        merged["expiredAt"] = current.get("expiredAt")
        # A closed job keeps its close record through a stale writer's
        # write-back: an "aborted" without who/when/why is an audit hole,
        # and the one-shot patrol timestamps must not restart either.
        for key in ("abortedAt", "abortNote", "heartbeatAt", "stuckAlertAt",
                    "closeRemindedAt", "closeEscalatedAt"):
            if current.get(key) is not None:
                merged[key] = current[key]
    old_seq = current.get("deliveredSeq") or 0
    new_seq = incoming.get("deliveredSeq") or 0
    old_text = (current.get("deliveredText") or "").strip()
    new_text = (incoming.get("deliveredText") or "").strip()
    if old_seq > new_seq or (old_seq == new_seq and old_seq and old_text and not new_text):
        # The other writer delivered a LATER reply: keep that one.  Same
        # seq but only one of the two has the text: keep the one that has it,
        # or the delivery record would be a seq with nothing attached.
        merged["deliveredSeq"] = old_seq
        merged["deliveredText"] = current.get("deliveredText")
        merged["deliveredLen"] = current.get("deliveredLen")
        merged["deliveredAt"] = current.get("deliveredAt")
        merged["state"] = "delivered"
    merged["deliveries"] = max(current.get("deliveries") or 0,
                               incoming.get("deliveries") or 0)
    # Where the job came from: the first writer that knew it wins.  A
    # writer that read the job file before the dispatch wrote the origin
    # down must not erase it - the group would never hear about the job.
    for key in ("originGroupId", "originGroupName"):
        if current.get(key) and not merged.get(key):
            merged[key] = current[key]
    # The brief: "first one wins", so the EARLIEST moment is kept.
    old_brief = current.get("briefPostedAt") or 0
    new_brief = incoming.get("briefPostedAt") or 0
    if old_brief and (not new_brief or old_brief < new_brief):
        merged["briefPostedAt"] = old_brief
    return merged


def write_order(order, pending_root, state_root, lock):
    """File a dispatched job, without losing another writer's update."""
    state_dir(state_root, pending_root)
    path = order_path(order["id"], pending_root)
    with lock(path):
        current = read_json(path, None)
        merged = merge_orders(current, order)
        write_json(path, merged, state_root, pending_root)
    return merged


def file_order_after_send(order, pending_root, state_root, lock):
    """File a job whose work order has ALREADY gone out.

    The lock on the job file can be contended, and the lock now refuses to
    give up silently - which is right in general and wrong here: the work
    order has reached the target, and a job that is not filed is a result
    that never comes back.  So the lock is tried first, and if the wait
    runs out the file is written anyway.  The write is a merge, so the
    worst case is two writers at once, which is still much better than
    losing the job.
    """
    try:
        return write_order(order, pending_root, state_root, lock)
    except ToolError:
        state_dir(state_root, pending_root)
        path = order_path(order["id"], pending_root)
        current = read_json(path, None)
        merged = merge_orders(current, order)
        write_json(path, merged, state_root, pending_root)
        return merged


def read_orders(pending_root, state_root):
    """Every filed job, newest first."""
    state_dir(state_root, pending_root)
    orders = []
    try:
        names = sorted(os.listdir(pending_root))
    except OSError:
        return orders
    for name in names:
        if not name.endswith(".json"):
            continue
        order = read_json(os.path.join(pending_root, name), None)
        if isinstance(order, dict) and order.get("id"):
            orders.append(order)
    orders.sort(key=lambda order: order.get("createdAt") or 0, reverse=True)
    return orders


def prune_orders(orders, now, pending_root, state_root, order_ttl):
    """Drop the jobs nobody will chase any more; return the ones that stay.

    An ABORTED job is pruned like a delivered one: the dispatcher's close
    is a decision that was recorded (abortedAt, abortNote), the file has
    said its piece, and a closed job must not pile up in pending/ for a
    day.  Within the TTL the file stays, so the record of the decision
    (and the "one job per target" history) is readable.
    """
    keep = []
    for order in orders:
        created = order.get("createdAt") or 0
        if order.get("state") in ("delivered", "expired", "aborted") \
                and now - created > order_ttl * 1000:
            path = order_path(order["id"], pending_root)
            lock = path + ".lock"
            # A lock that is HELD right now is left alone - the job and its
            # lock go together, but unlinking a lock somebody is holding
            # would let a second writer create a fresh file and lock that,
            # and two writers on one job file lose one of the two writes.
            if not lock_is_free(lock):
                keep.append(order)
                continue
            try:
                os.remove(path)
            except OSError:
                keep.append(order)  # leave it alone if it will not go
            else:
                # The lock that guarded it goes with it: it is an empty file
                # and the job it belonged to is gone.
                remove_lock_if_free(lock)
            continue
        keep.append(order)
    prune_target_locks(keep, pending_root)
    return keep


def prune_target_locks(orders, pending_root):
    """Remove the per-target locks of targets that have no live job left.

    A lock file that is HELD right now is left alone.  During a dispatch
    the target lock is held while the job is not filed yet, so a prune
    that unlinked it would let a second dispatcher create a fresh file and
    lock that - two jobs for one target, which is exactly what the lock is
    there to stop.
    """
    live = set(order.get("targetBotId") for order in orders
               if order.get("state") == "pending")
    try:
        names = os.listdir(pending_root)
    except OSError:
        return
    for name in names:
        if not name.startswith("target-") or not name.endswith(".lock"):
            continue
        target_id = name[len("target-"):-len(".lock")]
        if target_id in live:
            continue
        path = os.path.join(pending_root, name)
        remove_lock_if_free(path)


# --- the locks ----------------------------------------------------------------


def remove_lock_if_free(path):
    """Unlink a lock file, but only while it is provably free.

    The flock is HELD from the moment it is taken until the file is gone,
    and the inode it locked is compared with the path right before the
    unlink: if somebody re-created the file in the meantime, it is a
    different lock and must not be removed.  (Probing and then unlinking
    without holding the probe leaves a window in which a dispatcher takes
    the lock and then has it unlinked under its feet.)
    """
    try:
        import fcntl
    except ImportError:
        fcntl = None
    if fcntl is None:
        if lock_is_free(path):
            try:
                os.remove(path)
            except OSError:
                pass
        return
    try:
        handle = open(path, "a+")
    except OSError:
        return
    try:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return  # somebody holds it
        if not lock_path_is_current(handle, path):
            return  # the path is a different file now
        try:
            os.remove(path)
        except OSError:
            pass
    finally:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        handle.close()


def lock_is_free(path):
    """Whether the lock file at `path` is free to be removed.

    On Linux the flock is the truth: a file that cannot be locked is held.
    Where flock is missing the lock file holds the pid of the holder, and
    a file whose holder is still running is held too.  When nothing can
    prove that the lock is free the answer is "not free": a lock file that
    is left behind is only a stale file, but a lock that is removed while
    it is held breaks the one-live-job-per-target rule.
    """
    try:
        import fcntl
    except ImportError:
        fcntl = None
    if fcntl is not None:
        try:
            handle = open(path, "a+")
        except OSError:
            return False
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return False  # somebody holds it
        else:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            return True
        finally:
            handle.close()
    # No flock: the lock file holds the pid of the holder.
    try:
        with open(path, "r") as handle:
            raw = handle.read().strip()
    except OSError:
        return True  # no such file: nothing to remove
    try:
        pid = int(raw)
    except (TypeError, ValueError):
        return False  # cannot prove it is free
    return not pid_alive(pid)


def pid_alive(pid):
    """Whether a process is running - without disturbing it."""
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes
            kernel = ctypes.windll.kernel32
            handle = kernel.OpenProcess(0x1000, False, int(pid))
            if handle:
                kernel.CloseHandle(handle)
                return True
            # The handle is NULL: the process is gone, or we may not look
            # at it (ERROR_ACCESS_DENIED).  Only the first proves it is
            # dead.
            return kernel.GetLastError() == 5
        except Exception:
            return True  # cannot prove it is gone
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def file_lock(path, timeout=30.0, state_root=None, pending_root=None):
    """Hold a state file while it is read and written.

    Every bot's own server process has its own MCP server, and they all
    write the same files; the delivery timer writes them too.  Without a
    lock, two of them writing at the same time lose one of the two writes.

    On Linux the lock is an flock: the kernel gives it back when the holder
    dies, so a crash cannot leave it stuck.  The flock is taken
    non-blocking and polled, because a blocking flock waits for ever and
    ignores the timeout - and the target lock is held across the call to
    the host, which can take a while.  When the timeout passes the lock is
    NOT taken: the tool fails loudly, because two writers at once lose one
    of the two writes.

    Where flock is missing the lock is a lock file instead - taken with an
    exclusive create, waited for, and taken over when it is older than the
    timeout, so a crashed holder cannot block the tool for good.  It fails
    the same way when the timeout passes.
    """
    if state_root is not None and pending_root is not None:
        state_dir(state_root, pending_root)
    try:
        import fcntl
    except ImportError:
        return _LockFile(path, timeout)
    lock_path = path + ".lock"
    deadline = time.time() + timeout
    while True:
        handle = open(lock_path, "a+")
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            handle.close()
            if time.time() >= deadline:
                raise ToolError(
                    "另一个进程正拿着这个锁，等了 %d 秒还没拿到：%s"
                    % (max(1, int(round(timeout))), path))
            time.sleep(0.05)
            continue
        # The flock is on an inode.  If the file at the path is a DIFFERENT
        # inode now, somebody removed it and made a new one while we were
        # waiting: our flock is on a lock file that no longer exists, and
        # the next opener would lock the new one - two holders of "the
        # same" lock.  Drop it and take the lock that is really there.
        if not lock_path_is_current(handle, lock_path):
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            handle.close()
            if time.time() >= deadline:
                raise ToolError(
                    "这个锁文件刚刚被换掉了，等了 %d 秒还没拿到：%s"
                    % (max(1, int(round(timeout))), path))
            time.sleep(0.05)
            continue
        return _FileLock(handle)


def lock_path_is_current(handle, lock_path):
    """Whether the file at `lock_path` is the very inode `handle` holds.

    The check that keeps the "unlink a lock file" business safe: a lock
    file that is removed and re-created is a NEW lock, and whoever holds
    the old inode holds nothing.
    """
    try:
        return os.fstat(handle.fileno()).st_ino == os.stat(lock_path).st_ino
    except OSError:
        return False


def budget_lock(budget_path, lock):
    """Hold the budget file while it is read and written.

    The flood guard undercounts without it: two bots posting at the same
    time lose one of the two writes.
    """
    return lock(budget_path)


def target_lock(target_id, pending_dir, lock, timeout):
    """The lock that keeps one target from taking two jobs at once.

    It is held across the whole dispatch - the check for a live job, the
    send, and the filing of the job - because the check and the send are
    not one atomic step: two agents (in two server processes) could both
    read "no live job" and both send.  The lock is per target, so unrelated
    targets never wait on each other.

    The lock waits longer than the send it holds: it must not time out
    while the send is still running.
    """
    return lock(os.path.join(pending_dir, "target-%s" % target_id),
                timeout=timeout)


class _FileLock:
    """The lock handle, released when the block ends."""

    def __init__(self, handle):
        self.handle = handle

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        try:
            import fcntl
            fcntl.flock(self.handle.fileno(), fcntl.LOCK_UN)
        except (ImportError, OSError):
            pass
        try:
            self.handle.close()
        except OSError:
            pass
        return False


class _LockFile:
    """The lock file, for the systems without flock.

    The file is created with an exclusive create: whoever creates it holds
    the lock.  A lock file that is older than the timeout is taken over -
    the holder died and the lock would otherwise stay stuck.  When the
    timeout passes without the lock being taken, the tool fails: the lock
    is never silently skipped.
    """

    def __init__(self, path, timeout=30.0):
        self.path = path + ".lock"
        self.timeout = timeout
        self.held = False

    def __enter__(self):
        deadline = time.time() + self.timeout
        takeovers = 0
        while True:
            try:
                handle = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.write(handle, str(os.getpid()).encode("ascii"))
                os.close(handle)
                self.held = True
                return self
            except FileExistsError:
                if self._stale():
                    # The holder died: take the lock over.  Only a few times,
                    # so two stale holders cannot fight over it forever.
                    takeovers += 1
                    if takeovers > 3:
                        break
                    try:
                        os.remove(self.path)
                    except OSError:
                        pass
                    continue
                if time.time() >= deadline:
                    break
                time.sleep(0.05)
            except OSError:
                break
        # The lock could not be taken.  Going on without it would mean two
        # writers at once, and the merge in write_order is not enough to
        # make that safe - so the tool fails, and says what to do.
        raise ToolError(
            "另一个进程正拿着这个锁，等了 %d 秒还没拿到：%s"
            % (max(1, int(round(self.timeout))), self.path))

    def _stale(self):
        """Whether the holder is gone and the lock may be taken over.

        The threshold is deliberately LONGER than the timeout: a lock that
        is only as old as the timeout is still a lock somebody may be
        holding, and taking it over at the timeout boundary would turn
        "the wait timed out" into "the lock was stolen" - the one thing
        the timeout is supposed to prevent.
        """
        stale_after = max(self.timeout * 3, self.timeout + 30)
        try:
            return time.time() - os.path.getmtime(self.path) > stale_after
        except OSError:
            return True

    def __exit__(self, *exc):
        if self.held:
            try:
                os.remove(self.path)
            except OSError:
                pass
            self.held = False
        return False


# --- the guards that read the jobs --------------------------------------------


def when_text(moment):
    """A moment in ms, as a short local time string."""
    try:
        return time.strftime("%m-%d %H:%M", time.localtime((moment or 0) / 1000.0))
    except (TypeError, ValueError, OSError):
        return "不知道什么时候"


def blocking_job(target_id, orders, now, job_stale_seconds):
    """The live job that keeps a second job for the same target from going out.

    One live job per target.  Two jobs for the same bot at the same time
    cannot be told apart afterwards: the target runs them as background
    threads and they finish in any order, so a late report would be taken
    for the newer job's answer and the older job would never be answered
    at all.  A job that has waited longer than the stale limit no longer blocks
    anything - by then it is given up on anyway.
    """
    for order in orders:
        if order.get("targetBotId") != target_id:
            continue
        if order.get("state") != "pending":
            continue
        created = order.get("createdAt") or 0
        if now - created >= job_stale_seconds * 1000:
            continue
        return order
    return None


def dispatch_chain(caller_id, orders, depth=8):
    """Every bot upstream of the caller: its ancestors, nearest first.

    A job filed by A for B makes B's next dispatch part of A's chain, so the
    chain is the history of who handed work to whom.  A bot may have more
    than one parent - two different bots may have given it work - so the
    whole ancestry is walked, not only the newest parent edge: a ring that
    closes through the *older* parent is still a ring.
    """
    ancestors = []
    seen = {caller_id}
    frontier = [caller_id]
    for _ in range(depth):
        next_frontier = []
        for current in frontier:
            parents = []
            for order in orders:
                if order.get("targetBotId") != current:
                    continue
                parent = order.get("callerBotId")
                if not parent or parent in seen:
                    continue
                parents.append(parent)
            for parent in parents:
                if parent in seen:
                    continue
                seen.add(parent)
                ancestors.append(parent)
                next_frontier.append(parent)
        if not next_frontier:
            break
        frontier = next_frontier
    return ancestors
