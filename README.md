# 🗺️ 阿鑫地图翻译工具

一个桌面图形化工具，用于提取、翻译和回写 Minecraft 地图存档中的文本内容。**无需编程基础，开箱即用。**

> 本项目参考与致敬 [xmdhs/maptranslate](https://github.com/xmdhs/maptranslate) 的核心思路，在此基础上开发了完整的图形界面和机器翻译集成，让地图翻译更加便捷。

---

## ✨ 功能亮点

- **一键扫描** — 自动读取地图存档中的所有文本（告示牌、NPC 名称、命令方块、书本、计分板等）
- **可视化翻译** — 图形界面展示原文表格，点击即可翻译，支持搜索筛选
- **多引擎机器翻译** — 内置 Google、MyMemory、必应(Bing)、百度翻译，国内用户也可直连使用
- **批量翻译 + 取消** — 一键批量翻译数百条文本，随时可取消
- **导出/导入** — 导出为 JSON 或 CSV（可用 Excel 编辑），支持导入继续编辑
- **安全回写** — 自动创建备份，将翻译写回地图文件，进游戏即可看到效果
- **大模型翻译** — 支持 OpenAI / DeepSeek / 通义千问 等任意大模型 API

## 📸 界面预览

> *（截图待补充）*

主要界面：
- 顶部：选择地图目录 + 扫描按钮
- 中部：文本表格（原文 | 类型 | 坐标 | 文件 | 翻译状态）
- 右侧：翻译编辑器（输入翻译 + 保存/复制/清空）
- 底部：一键翻译、导出、导入、回写按钮

## 🎯 适用范围

| 内容类型 | 说明 |
|---------|------|
| 告示牌 | Sign 的 4 行文字 |
| NPC 名称 / 实体名 | 盔甲架、自定义生物等显示名称 |
| 命令方块 | 命令中的文本（如 /tellraw、/entitydata） |
| 书与笔 | 书中的页面文字 |
| 世界名称 | 地图在游戏内显示的名称 |
| 计分板 | 记分板目标显示名称 |

**兼容性：** 支持 Minecraft 1.8 及以上版本的 Java 版地图存档。基岩版暂不支持。

## 🚀 快速开始

### 环境要求

- Python 3.11+
- Windows / macOS / Linux

### 安装步骤

```bash
# 1. 下载本项目
git clone https://github.com/你的用户名/地图翻译工具.git
cd 地图翻译工具

# 2. 安装依赖
pip install -r requirements.txt

# 3. 启动工具
python app.py
```

### 使用流程

```
1. 点击「浏览」 → 选择你的 MC 地图存档文件夹
   （通常位于 .minecraft/saves/地图名/）

2. 点击「扫描」 → 等待扫描完成
   （工具会自动识别所有可翻译文本）

3. 在表格中点击某条文本 → 右侧编辑器输入翻译

4. 点击「一键翻译」 → 选择范围和引擎 → 自动批量翻译

5. （可选）点击「导出」备份翻译文件

6. 确认翻译无误后 → 点击「应用到地图」
   （工具会自动创建 .bak 备份）
```

### 翻译引擎说明

| 引擎 | 国内使用 | 需要配置 |
|------|---------|---------|
| **MyMemory** | ✅ 免费直连 | ❌ 无需配置 |
| **必应翻译 (Bing)** | ✅ 免费直连 | ❌ 无需配置 |
| **百度翻译** | ✅ 需注册 | ⚠️ 需申请 API Key |
| **Google 翻译** | ❌ 需梯子 | ❌ 无需配置 |
| **大模型 (OpenAI 兼容)** | 看服务商 | ⚠️ 需填写 API 地址和 Key |

> **推荐：** 国内用户首选 **MyMemory** 或 **必应翻译**，免费且无需配置。

## 🏗️ 工作原理

```mermaid
graph LR
    A[地图存档] --> B[解析 .mca 文件]
    B --> C[zlib 解压 Chunk]
    C --> D[nbtlib 解析 NBT]
    D --> E[提取文本字段]
    E --> F[展示到图形界面]
    F --> G[翻译]
    G --> H[重建 JSON 组件]
    H --> I[修改 NBT]
    I --> J[zlib 压缩]
    J --> K[写回 .mca 文件]
```

详细来说：

1. **解析地图文件：** 读取 `region/*.mca` 文件（Anvil 格式），解析 8KB 头部定位每个区块(chunk)的位置
2. **解压数据：** zlib 解压每个 chunk 的二进制数据
3. **解析 NBT：** 使用 nbtlib 库解析 Minecraft 的 NBT 树形数据格式
4. **提取文本：** 递归遍历 NBT 树，找到所有可翻译的文本字段
5. **解析 JSON 组件：** Minecraft 的文本采用 JSON 格式存储（如 `{"text":"Hello"}`），需要解析提取纯文本
6. **回写翻译：** 重建 JSON 组件 → 修改 NBT 中的值 → zlib 压缩 → 写回文件

## 📂 项目结构

```
├── app.py                 # GUI 主程序（CustomTkinter）
├── translator.py          # 翻译引擎集成（Google / Bing / 百度 / MyMemory / 大模型）
├── nbt_walker.py          # NBT 遍历 + 文本提取引擎
├── mca_reader.py          # .mca 区域文件读取器
├── text_extractor.py      # JSON 文本组件解析器
├── apply_translation.py   # 翻译回写引擎
├── writer.py              # JSON/CSV 导出导入
├── models.py              # 数据模型定义
├── utils.py               # 工具函数
├── requirements.txt       # Python 依赖
└── README.md              # 使用说明（本文件）
```

## ❓ 常见问题

**Q：对原地图文件有风险吗？**
A：回写前会自动创建 `.bak` 备份，即使出问题也可以恢复原始地图。

**Q：支持哪些 MC 版本？**
A：主要支持 Minecraft Java 版 1.8+。1.8 之前的版本使用了不同的区块格式（MCRegion），暂不支持。

**Q：翻译后游戏中没变化？**
A：检查是否已经「应用到地图」。如果已经回写，请重新进入游戏或执行 `/reload`。

**Q：支持基岩版吗？**
A：暂不支持。基岩版使用不同的存档格式。

**Q：批量翻译太慢怎么办？**
A：国内用户推荐使用 MyMemory 或必应翻译（无需梯子）。如果文本量很大，可以购买大模型 API（如 DeepSeek）获得更快的翻译速度。

## 📚 参考与致谢

本项目受以下开源项目启发：

- **[maptranslate](https://github.com/xmdhs/maptranslate)** (Go) — 核心工作流程的参考，由 xmdhs 开发
- **[Tnze/go-mc](https://github.com/Tnze/go-mc)** (Go) — NBT 和 Region 文件操作库
- **[nbtlib](https://github.com/vberlier/nbtlib)** (Python) — Python NBT 解析库
- **[deep-translator](https://github.com/nidhaloff/deep-translator)** (Python) — 多引擎翻译封装库
- **[CustomTkinter](https://github.com/TomSchimansky/CustomTkinter)** (Python) — 现代化 GUI 框架

### 格式规范参考

- [Minecraft Wiki: NBT 格式](https://minecraft.wiki/w/NBT_format)
- [Minecraft Wiki: Anvil 文件格式](https://minecraft.wiki/w/Anvil_file_format)
- [Minecraft Wiki: 区块格式](https://minecraft.wiki/w/Chunk_format)

## 📄 许可证

本项目仅供学习交流使用。Minecraft 版权归 Mojang Studios 所有。

---

*如有问题或建议，欢迎提交 Issue 或 Pull Request。*
