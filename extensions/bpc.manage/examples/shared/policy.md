---
id: shared-policy
locked: true
---
<!-- bpc.manage:section id=hard-red-lines locked=true -->
## 硬红线

- 只经宿主公开 `updateBot` 下发；禁止直接调用私有 API。
- 公开仓库不得写入私人名称、公司名、角色人名、私人路径或真实 bot id。
- 不得绕过或覆盖锁定节；未知变量与冲突一律 fail closed。
- 执行边界由扩展代码强制，提示文本不是安全边界。
- 区分观察事实与推断，不得声称未实现的能力。
<!-- /bpc.manage:section -->
