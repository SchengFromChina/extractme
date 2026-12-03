# ADR-0003：自绘左→右 tidy tree，而不是嵌套 Rich 容器

- 状态：已采纳
- 日期：2026-12-03

## 背景

DESIGN 要求左→右树、框线、箭头、CJK 对齐、鼠标命中区域、Focus、minimap 与滚动；Textual 内置 Tree 是上→下且不支持任意框内多行布局。

## 决策

- 纯函数 `tui/layout.py`：转置 Reingold–Tilford，叶子按序分配行，父节点居中，边用正交折线。
- 纯函数 `tui/render.py`：固定视口字符网格，逐单元格写入宽字符（`rich.cells.cell_len`），同时产出节点/按钮/minimap 命中矩形。
- `TreeCanvas` 只负责状态、滚动、鼠标与调用渲染；UI 测试可直接断言布局与字符网格。
- 超过 200 节点自动折叠、minimap 自动寻找不覆盖节点的角落。

## 后果

- 布局与渲染可单测、快照稳定，不受 Rich/Textual 表格实现变化影响。
- 需要自己处理宽字符、裁剪、滚动和命中测试；已用 CJK 单测覆盖。
