# 画世界的地图翻译工具

用于 Minecraft Java 版剧情和冒险地图的桌面翻译工具。扫描玩家可见的文本，批量翻译或逐条校对，再将译文写入独立的汉化副本。

## 界面预览

![地图翻译工作台浅色界面，展示地图信息、文本列表和翻译设置](assets/readme/workbench-light.png)

## 功能

- 提取告示牌、书页、命令消息、物品名称和描述等文本。
- 支持 OpenAI 兼容接口（如 DeepSeek）和 DeepL，可切换经济、标准、精细三种翻译模式。
- 支持搜索、筛选、人工确认和锁定，以及 JSON、CSV 导入导出。
- 安全回写提供预检和任务恢复，涉及交互或地图逻辑的部分文本会受保护。

## 快速开始

使用 Python 3.11 或更新版本。Windows 可双击 `start_app.bat`，也可在项目目录执行：

```bash
python -m pip install -r requirements.txt
python app.py
```

1. 点击「选择地图」，选中 Minecraft 存档目录，再点「扫描文本」。
2. 打开「翻译选项」配置引擎并选定范围，或在「人工校对」中直接编辑。
3. 核对译文后打开「安全回写」，为汉化副本选择独立目录，先检查预检结果再确认写入。
4. 在游戏中加载汉化副本，检查对话、告示牌和关键交互。

API 密钥通过程序填写。翻译配置、缓存和校对记录可在「本地数据」中查看，请妥善保管。基岩版存档不在支持范围内。

## 致谢

工作流程参考 [xmdhs/maptranslate](https://github.com/xmdhs/maptranslate)。界面采用 [CustomTkinter](https://github.com/TomSchimansky/CustomTkinter) 和 [Lucide 图标](assets/workbench/LICENSE-Lucide.txt)。
