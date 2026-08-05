# Minecraft 地图翻译工具 — 技术总结与项目规划

## 一、背景与问题

Minecraft 地图存档中的文字内容（告示牌、NPC对话、物品名、书名、计分板、生成点等）全部硬编码在存档文件中，没有标准的 i18n 机制。手动翻译需要：
1. 理解 Minecraft 存档格式
2. 从二进制文件中提取所有文本
3. 翻译后正确写回

## 二、Minecraft 1.8 存档格式解析

### 2.1 目录结构
```
saves/<地图名>/
├── level.dat              # GZip 压缩的 NBT，包含世界生成点、游戏规则、等级名等
├── level.dat_old          # level.dat 的上次备份
├── CREDITS.txt            # 制作人员名单（纯文本）
├── resources.zip          # 资源包（内含 en_US.lang / zh_CN.lang）
├── data/
│   └── scoreboard.dat     # GZip 压缩的 NBT，计分板数据
├── region/                # 最重要的目录
│   ├── r.0.0.mca          # 区域文件：坐标 x=0~511, z=0~511
│   ├── r.0.-1.mca         # 区域文件：坐标 x=0~511, z=-512~-1
│   ├── r.19.0.mca         # 区域文件：坐标 x=9728~10239, z=0~511
│   └── ...                # 每个 .mca 覆盖 32×32 个区块 (512×512 方块)
└── entities/              # 1.8 后实体数据可能在这里（可选）
```

### 2.2 region/.mca 区域文件格式（Anvil 格式）

每个 .mca 文件包含 1024 个 chunk（32×32），结构如下：

**Header（8KB = 2 × 4096 字节）**
- **Location Table**（4KB）：4096 字节，1024 条记录，每条 4 字节
  - 前 3 字节：sector offset（从文件头开始算的 4KB 扇区号）
  - 最后 1 字节：sector count（该 chunk 占用的扇区数）
- **Timestamp Table**（4KB）：4096 字节，1024 条记录，每条 4 字节时间戳

**Chunk Data（从第 2 个扇区即 offset 8192 开始）**
每个 chunk 的结构：
```
[4字节: 压缩后数据长度(comp_len)][1字节: 压缩方式(0=gzip, 1=zlib, 2=unused, 3=lz4)][comp_len字节: 压缩数据]
```
- 压缩方式通常为 2（zlib）
- zlib 流以 `78 9C` 开头
- 解压后得到 NBT 格式的 chunk 数据

### 2.3 NBT（Named Binary Tag）格式

NBT 是一种树形二进制格式，关键类型：
| 类型 ID | 名称 | 说明 |
|---------|------|------|
| 0 | TAG_End | 结束标记 |
| 1 | TAG_Byte | 1字节有符号整数 |
| 2 | TAG_Short | 2字节大端有符号整数 |
| 3 | TAG_Int | 4字节大端有符号整数 |
| 8 | TAG_String | 2字节大端长度前缀 + UTF-8 字符串 |
| 9 | TAG_List | 1字节元素类型 + 4字节长度 + 元素序列 |
| 10 | TAG_Compound | 键值对集合，以 TAG_End 结尾 |

TAG_String 的二进制结构：
```
[1字节: 类型=0x08][2字节: 键名长度(大端)][键名字节][2字节: 字符串值长度(大端)][字符串UTF-8字节]
```

### 2.4 Chunk NBT 结构（解压后）
```
TAG_Compound("") {
    TAG_Compound("Level") {
        TAG_Int("xPosition")
        TAG_Int("zPosition")
        TAG_List("Entities") { ... }      // 实体列表（含 NPC、盔甲架等）
        TAG_List("TileEntities") { ... }  // 方块实体列表（含告示牌）
        TAG_List("Sections") { ... }
        ...
    }
}
```

### 2.5 告示牌（Sign）的存储位置

在 TileEntities 列表中，每个 id="minecraft:sign" 的实体：
```
TAG_Compound {
    TAG_String("id") = "minecraft:sign"
    TAG_Int("x")
    TAG_Int("y")
    TAG_Int("z")
    TAG_String("Text1") = '{"text":"Hello"}'
    TAG_String("Text2") = '{"text":"World"}'
    TAG_String("Text3") = '{"text":""}'
    TAG_String("Text4") = '{"text":""}'
}
```
文本实际采用 JSON 格式存储，如 `'{"text":"Trigger"}'`。

### 2.6 NPC 对话 / CustomName 的存储

NPC 对话主要存在于两类位置：

**A. 命令方块（Command Block）中**
在 TileEntities 中 id="minecraft:command_block"：
```
TAG_Compound {
    TAG_String("Command") = "entitydata @e[type=armor_stand,...] {CustomName:\"对话文本\"}"
    TAG_Int("x") / TAG_Int("y") / TAG_Int("z")
}
```
对话文本嵌入在 Command 字符串中，需要正则提取。

**B. 实体的 CustomName 字段**
在 Entities 列表中：
```
TAG_Compound {
    TAG_String("id") = "minecraft:armor_stand"
    TAG_String("CustomName") = "{\"text\":\"需要帮助吗？\"}"
    TAG_Int("x") / TAG_Int("y") / TAG_Int("z")
    TAG_IntArray("UUID")
    ...
}
```

### 2.7 level.dat — 生成点与基础信息

GZip 压缩的 NBT，结构：
```
TAG_Compound("") {
    TAG_Compound("Data") {
        TAG_Int("SpawnX")      // 世界生成点 X
        TAG_Int("SpawnY")      // 世界生成点 Y
        TAG_Int("SpawnZ")      // 世界生成点 Z
        TAG_String("LevelName")
        TAG_Compound("Player") {
            TAG_Int("SpawnX")  // 玩家的个人生成点（床的位置）
            TAG_Int("SpawnY")
            TAG_Int("SpawnZ")
            TAG_List("Pos")
            TAG_List("Inventory")
            ...
        }
        ...
    }
}
```
注意：Data 下的 SpawnX/Y/Z 是**世界默认生成点**，Player 下的是**玩家个人生成点**。修改世界生成点要改 Data 下的。

### 2.8 书本（书与笔）的存储格式 ⚠️ 两种页面格式

地图中的书存放在箱子的 `Items` 列表里，关键差异在于页面字段 `tag.pages` 的存储格式：

**A. 已签名的书（written_book）— 页面是 JSON 文本组件**

```
TAG_Compound {   // id="minecraft:written_book"
    TAG_List("tag") {
        TAG_List("pages") {
            [0] = '"Geothermal Facility 3\nQuarterly Report\n..."'   ← 带 JSON 引号的组件
            [1] = '"Investor Notes:\n\n..."'
        }
    }
}
```

**B. 未签名的书（writable_book）— 页面是纯字符串**

```
TAG_Compound {   // id="minecraft:writable_book"
    TAG_List("tag") {
        TAG_List("pages") {
            [0] = 'Reset Checklist'       ← 无引号纯字符串
            [1] = 'Go to Sanctuary\n...'
        }
    }
}
```

**⚠️ 经验教训：** 扫描时对非 JSON 的纯字符串页会存 `original_component = json.dumps(text)`（即 `'"Reset Checklist"'`），看起来像 JSON 组件。若写回时统一用 `rebuild_component()` 重建，会在纯字符串页前加一对字面量引号 `'"重置清单"'`，而游戏按纯文本渲染未签名的书 → 玩家看到带引号的异常文本。

**正确做法（本项目 apply_translation.py 的 `is_plain_book_page()`）：** 写回时按**目标字段原值的格式**自适应——路径以 `pages[N]` 结尾且原值不以 `{`/`[`/`"` 开头 → 判定为纯字符串页，直接写入无引号的中文；否则按 JSON 组件用 `rebuild_component()` 重建。这样两种书都能正确写回。

## 三、maptranslate 工具的完整分析

### 3.1 技术架构

**语言**：Go（使用 Tnze/go-mc NBT 库 + region 文件库）
**工作模式**：4 种模式，核心基于 JSON 中间文件

### 3.2 模式 1：提取（Extract）
```
region/*.mca + entities/*.mca  →  data.json
```
- 用 `region.Load(f)` 打开每个 .mca
- 用 `rg.ReadSector(x, z)` 读取每个 chunk
- 解压 zlib 后，用 `nbt.Unmarshal` 反序列化为 `NbtHasText` 结构体
- **关键：递归反射遍历所有 struct 字段**，对每个 `string` 类型的值提取
- 为每个实体记录：
  - `UUID`（从 UUID 或 UUIDLeast+UUIDMost 转换）
  - `POS`（x, y, z 坐标）
  - `PATH`（完整路径映射，如 `"TileEntities[3].Text1" → "Hello"`）
  - `Root`（根级路径，如 `"TileEntities"`）

### 3.3 模式 3：去重合并（Deduplicate）
```
data.json  →  lang.json
```
- 遍历所有 PATH 中的文本值
- 对每个文本计算 SHA256 哈希
- 按哈希去重，生成 `lang.json`：
  ```json
  [{"SHA256": "abc123...", "TEXT": "Hello World"}, ...]
  ```
- 用户编辑 lang.json，把 TEXT 改为中文

> **⚠️ 本项目与本思路的关键区别：** 本项目**不在扫描阶段按文本去重**。同一段英文文本可能出现在多个位置（多本相同的书、多个相同告示牌）。若扫描时按文本去重，重复位置会被丢弃、不进翻译集，回写时那些位置没有翻译可写 → 游戏里仍是英文（本项目实际踩过这个坑）。因此本项目扫描**保留所有出现位置**（同一文本每个位置各一条），批量翻译时在 `translator.batch_translate()` 内按唯一原文去重、只调一次引擎，再把结果广播给所有相同位置——既不多发请求，又不漏掉任何位置。

### 3.4 模式 4：应用翻译到 data.json
```
data.json + lang.json  →  更新后的 data.json
```
- 读取 data.json 和翻译后的 lang.json
- 用 SHA256 匹配原文和译文
- 在 data.json 中查找对应路径，替换值

### 3.5 模式 2：写回（Write Back）
```
更新后的 data.json  →  region/*.mca
```
- 用 `region.Open(filePath)` 重新打开每个 .mca
- 读取原始 chunk 数据（保留非文本字段）
- 用 `nbt.Unmarshal` 解析为 `map[string]any`
- **根据 UUID 或坐标匹配实体**，找到对应的 map 位置
- 用路径（如 `"TileEntities[3].Text1"`）找到字符串字段并替换
- 用 `nbt.Marshal` 序列化回 NBT
- zlib 压缩后用 `rg.WriteSector(x, z, bb)` 写回

### 3.6 核心数据结构
```go
type Region[T any] struct {
    FilePath string
    Chunk    []Chunk[T]
}
type Chunk[T any] struct {
    X, Z int
    Data  T
}
type Entities struct {
    UUID string            // UUID十六进制
    POS  []int             // [x, y, z]
    PATH map[string]string // "TileEntities[0].Text1" → "文本"
    Root string            // "TileEntities"
}
```

### 3.7 关键依赖
- `github.com/Tnze/go-mc/nbt` — NBT 序列化/反序列化
- `github.com/Tnze/go-mc/save/region` — .mca 文件读写（标准 Anvil 格式）
- `github.com/stretchr/objx` — 通过路径字符串操作嵌套 map

## 四、必须避免的常见错误（经验教训总结）

### 4.1 ⚠️ NBT 写回必须用库，不要裸操作字节
- **错误做法**：手动定位 TAG_String 的偏移量，替换字节内容
  - 中文字符 UTF-8 编码长度不同（1→3 字节），会破坏整个 NBT 结构
  - NBT 的字符串有 2 字节长度前缀，改长度后所有后续字段偏移都错
- **正确做法**：nbt.Unmarshal → 修改内存对象 → nbt.Marshal → 标准 API 写入

### 4.2 ⚠️ 不要手动计算 zlib 长度
- **错误做法**：解压后修改内容，手动计算新的压缩长度和 offset
  - 很容易算错，导致 chunk 损坏（表现为游戏报错或数据丢失）
- **正确做法**：用 `region.WriteSector(x, z, compressedBytes)` 标准 API

### 4.3 ⚠️ 只读 level.dat_old 不要写
- level.dat_old 是自动备份，修改了可能被游戏覆盖还原

### 4.4 ⚠️ 拆分 Data 和 Player 的生成点
- level.dat 中有两个 SpawnX/Y/Z：Data（世界默认）和 Player（玩家个人）
- 修改世界初始生成点必须改 Data 下的
- Player 下的 SpawnX/Y/Z 表示玩家床的位置，不需要动

### 4.5 ⚠️ 文本匹配策略
- 最优：按 UUID 匹配（唯一确定）
- 次优：按坐标 (x, y, z) 匹配（同一个位置不会有重复实体）
- 最差：按文本内容匹配（相同文本可能出现在多处）

### 4.6 ⚠️ 压缩方式标记
- Minecraft 1.8 的 .mca chunk 前有一个**压缩方式字节**（在长度字段后）
- 值是 `2` 表示 zlib
- 解压/压缩时要注意这个字节不能丢

### 4.7 ⚠️ 扫描阶段不要按文本去重（血泪教训）
- **错误做法**：扫描时按 `(原文, 类型)` 去重，只保留第一次出现的文本
  - 同一段英文出现在多个位置（多本相同的书、多个相同的告示牌），重复位置被丢弃
  - 翻译集里根本没有那些位置 → 回写时无处可写 → 游戏里仍是英文
  - 本项目曾因此漏翻整本书（测试地图书本 7 条实际是 9 条，去重吞掉 2 条）
- **正确做法**：
  - **扫描保留所有出现位置**（每个位置一条，靠 `uid` 唯一标识，写回按坐标+字段定位）
  - **翻译阶段去重**：`translator.batch_translate()` 按唯一原文只调一次引擎，结果广播给所有相同位置
  - 这样既省翻译请求，又不漏任何位置

### 4.8 ⚠️ 扫描过滤单字符文本会吞掉翻译后的单字词
- **现象**：全量往返测试时，翻译回写后重扫条目数变少（如 729 → 715）。逐字段核对 NBT 原始数据，**数据并未丢失**——丢失的是那些被翻译成**单汉字**的条目（`money`→`钱`、`chunk`→`块`、`The`→`这`），它们被扫描器的 `len(text)<=1` 过滤掉了。
- **后果**：字段在游戏里正常显示，但工具扫不到 → 用户无法编辑/导出/再次翻译这些条目，重复翻译会"漏翻"。多语言（任意语言→中文）场景翻译出单字词更常见，问题更明显。
- **正确做法**：`is_valid_text()` 里单字符过滤改为**只过滤非 CJK 的单字符**——`@` 这类占位 `CustomName` 仍被过滤，而单汉字（`'一' <= ch <= '鿿'`）保留。实测：英文原版 729 条、翻译后重扫仍 729 条，14 条单字 CJK 全部保留。

## 五、语言选项与多语言翻译（2026-08-05 新增）

批量翻译支持**任意源语言 → 目标语言**，不再固定"英文→中文"。

### 5.1 语言表与引擎码映射

`translator.py` 定义 `LANGUAGES` 表：每条目是内部**规范语言码**（同时被 Google / deep_translator 理解）+ GUI 显示 label + 各引擎特有语言码。

| 规范码 | label | Bing 码 | 百度码 |
|--------|-------|---------|--------|
| auto | 自动检测 | auto-detect | auto |
| zh-CN | 简体中文 | zh-Hans | zh |
| zh-TW | 繁体中文 | zh-Hant | cht |
| ja | 日语 | ja | jp |
| ko | 韩语 | ko | kor |
| fr | 法语 | fr | fra |
| ... | ... | ... | ... |

`engine_lang_code(code, engine)` 把规范码换算成引擎码。三个关键映射（实测确认）：
- **Bing 不认 `zh-CN`/`zh-TW`**，简体是 `zh-Hans`、繁体是 `zh-Hant`、自动检测是 `auto-detect`
- **百度不认 `zh-CN`**，简体是 `zh`、繁体是 `cht`——旧代码把 `target='zh-CN'` 直接传给百度会抛 `LanguageNotSupportedException`，导致百度引擎一直构造失败返回 None（**本次顺带修复**）
- Google 直接用规范码

### 5.2 GUI 与透传

`app.py` 的 `BatchTranslateDialog` 增加"翻译语言"区：**源语言**下拉（默认"自动检测"，可选英/日/韩/法等）+ **目标语言**下拉（默认"简体中文"）。确认框显示 `{源语言} → {目标语言}`。选择结果经 `_start_batch_translate` → `_batch_worker` 透传给 `batch_translate(source=, target=)`。

### 5.3 验证要点

- 各引擎对 `source='auto'` 都原生支持（Google/Bing/百度实测通过）
- 往返测试：英文原版 → `auto→zh-CN` → 回写 → 重扫，729 条全部生效、0 失败、0 空
- GUI 对话框需真机验证（无头环境无法启动 customtkinter）

### 5.4 引擎配置持久化 + 大模型多配置（2026-08-06 新增）

**痛点**：每次选大模型翻译都要重填 API Key / 接口地址 / 模型，很麻烦。

**存储结构**（`translator.py`）：
- 配置文件 `CONFIG_FILE = 程序目录/config.json`，模块加载时 `_load_config()` 读入，任何配置变更后 `_save_config()` 落盘（`indent=2, ensure_ascii=False`）。损坏/缺失时静默容错。
- `_engine_configs` 对**大模型引擎改为 `{profile_name: {api_key, base_url, model}}` 多配置字典** + `_active_openai` 记录当前激活名；**百度保持单配置** `{appid, appkey}`。两者都落盘。
- 大模型新增 helpers：`get_openai_profiles()`、`get_openai_profile(name)`、`get_active_openai()`（激活项或回退首项）、`get_active_openai_name()`、`set_active_openai(name)`、`add_openai_profile(name, config)`（新增即激活）、`delete_openai_profile(name)`（删激活项回退首项，删空置 None）。
- `is_engine_configured('OpenAI 兼容')` = 存在激活配置；`set_engine_config('百度', ...)` 现在会持久化（旧版只写内存 dict）。

**GUI**（`app.py`）：
- `BatchTranslateDialog` 选中「大模型翻译」时显示配置下拉 + 「管理配置」按钮，其余引擎隐藏；`_confirm` 返回 `openai_profile`。
- `ProfileManagerDialog`：列表展示已保存配置（模型 + [当前] 标记），支持「设为当前 / 新建配置 / 删除」。
- `ProfileEditDialog`：新建配置表单（配置名 + API Key + 接口地址 + 模型），保存即激活。
- `_start_batch_translate`：选大模型时用下拉选中的配置 `set_active_openai()`；无任何配置则引导打开管理对话框新建。

**验证**：临时脚本覆盖 保存→重载→切换→删除回退→删空→损坏容错 全链路，全部通过。GUI 需真机验证。

## 六、可视化工具的产品构想

### 5.1 核心架构设计
```
┌─────────────────────────────────────────────────┐
│                   前端 UI                        │
│  （React / Electron / Tauri）                    │
│  ┌──────────┐  ┌──────────┐  ┌───────────────┐  │
│  │ 文件选择   │  │ 文本列表   │  │ 预览/替换     │  │
│  │ + 扫描    │  │ 筛选/查找  │  │ 翻译编辑器    │  │
│  └──────────┘  └──────────┘  └───────────────┘  │
└────────────────────┬────────────────────────────┘
                     │ IPC / REST
┌────────────────────▼────────────────────────────┐
│                 后端引擎                          │
│  （Go / Rust / Python）                          │
│  ┌──────────┐  ┌──────────┐  ┌───────────────┐  │
│  │ MCA解析   │  │ NBT处理   │  │ data.json     │  │
│  │ 引擎      │  │ 引擎      │  │ 生成/回写     │  │
│  └──────────┘  └──────────┘  └───────────────┘  │
└─────────────────────────────────────────────────┘
```

### 5.2 核心功能模块

**模块 A：地图扫描引擎**
- 接受用户选择的地图目录
- 自动遍历 `region/*.mca` 和 `entities/*.mca`
- 解析每个 chunk，提取所有 string 类型字段
- 对每个文本记录：内容、位置（区域文件 + 坐标）、类型（告示牌/物品名/CustomName 等）
- 输出到一个结构化 JSON 中间文件

**模块 B：文本管理面板**
- 表格展示所有提取的文本，支持：
  - 分页/搜索/筛选（按类型、按区域）
  - 原文 ↔ 译文并排显示
  - 批量替换（正则表达式、查找替换）
  - 去重显示（相同文本合并）
  - 上下文预览（该文本所在位置的截图或坐标）
- 翻译进度统计（已翻译/总数百分比）

**模块 C：翻译导入/导出**
- 导出翻译为通用格式（JSON / CSV / XLSX）
- 支持机器翻译 API 集成（百度翻译/DeepL/ChatGPT）
- 导入已翻译文件

**模块 D：回写引擎**
- 把翻译后的文本写回 .mca 文件
- 支持备份原始文件
- 逐 chunk 验证写回成功
- 支持选择性回写（只回写部分翻译）

**模块 E：地图预览（可选高级功能）**
- 用小地图或 3D 预览显示地图结构
- 在预览中高亮显示有文本的位置
- 点击位置直接编辑

### 5.3 用户工作流程
```
1. 选择地图文件夹
2. 点击"扫描" → 列出所有可翻译文本
3. 在列表中进行翻译（手动输入 / 批量替换 / API翻译）
4. 预览翻译效果
5. 点击"应用" → 写回地图文件
6. 进游戏验证
```

### 5.4 技术选型建议

**后端语言对比：**
| 语言 | NBT支持 | .mca支持 | 适合规模 |
|------|---------|----------|----------|
| **Go** | Tnze/go-mc ✅ | 有 | 最佳性能，原生并发 |
| **Python** | nbtlib / pynbt | 需自写 | 开发快但性能差 |
| **Rust** | quark_nbt / fastanvil | 有 | 性能最好但门槛高 |

**推荐方案**：Go 做后端引擎（直接基于 maptranslate 改）+ React 前端（Tauri 或 Electron 做壳）

**关键依赖：**
- NBT 解析：`github.com/Tnze/go-mc/nbt`
- Region 文件：`github.com/Tnze/go-mc/save/region`
- JSON path 操作：`github.com/stretchr/objx`

### 5.5 注意事项
- .mca 文件可能很大（上百 MB），需要流式处理
- 需要处理 1.2 ~ 最新版的不同 NBT 格式差异
- text component 格式可能是 `{"text":"..."}` 或直接 `"..."` 字符串
- 命令方块中的文本嵌套在 Command 字符串中，需要额外解析
- 部分文本（如实体 id）不能翻译，需要智能过滤

## 七、参考资料

### 格式规范
- Minecraft 1.8 的 NBT 格式：`https://minecraft.wiki/w/NBT_format`
- Anvil 文件格式：`https://minecraft.wiki/w/Anvil_file_format`
- Minecraft Wiki：区块格式章节

### 开源项目参考
- `maptranslate`（Go）：核心流程参考，`github.com/xmdhs/maptranslate`
- `Tnze/go-mc`（Go）：NBT 和 region 文件库，`github.com/Tnze/go-mc`
- `nbtlib`（Python）：Python NBT 库，`github.com/vberlier/nbtlib`
- `mcaselector`（Java）：地图查看/编辑工具，`github.com/Querz/mcaselector`
- `amecs`：Chunk 查看器

### 已知问题
- UTF-8 字符串长度变化：修改 NBT 中 TAG_String 值时需要重新 marshal
- 命令方块中的 JSON 转义：Command 字段中的引号需要正确处理
- 低版本 chunk 格式可能不同（1.2 之前用 MCRegion 格式而非 Anvil）
