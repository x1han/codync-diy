# History

- **2026-12-18 (v2 review draft)**: Defined 3 JSON Schemas (Spec, Handoff Artifact,
  Verdict) and the state-machine spec v2 after one independent review round.
- **2026-12-18 (v3 implementation)**: Implemented the approved MVP in Python stdlib:
  board state machine with hash-chained history, strict validation, deterministic gate
  runner, isolated verifier sandbox, dispatcher, parent/child fan-in, circuit breaker,
  human brief + at-most-once notification adapters, offline unittest/mutation suites,
  and CI. Renamed `consecutive_failures` to `failed_rounds` and added State/History schemas.
- **2026-12-18 (v0.1.0)**: Independent repository release; fixed verifier summary leak and
  malformed-verifier stuck state, tightened external schema timestamps, added targeted
  verify-retry/undecidable/malformed tests, and ran the controlled dual-repo Claude benchmark
  as the release gate (both arms passed; baseline 20.021s / 96,860 tokens vs blackboard
  36.947s / 342,664 tokens on `DeepSeek-Flash[1m]`; see
  `benchmarks/dual-repo-2026-12-18.json`).
