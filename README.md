# Dettato WebUI

给 [Dettato](https://github.com/kobimusic/dettato) 做的非官方简易交互界面。目前只测试了 Windows 平台。

---

## 快速开始

前置只有一个：装好 [uv](https://docs.astral.sh/uv/)。

然后**双击 `setup.bat`**。它会自动建 `.venv`、装依赖、装 dettato、下权重（108 MB，断点续传）、
自检并启动。全程可重复执行，装过的都会跳过。

之后日常启动：双击 `run.bat`，或

```bash
python app.py                 # 用项目自己的 .venv 解释器
python app.py --port 8080
python app.py --no-browser
```

Linux / macOS：

```bash
bash scripts/init.sh
bash run.sh
```

换 torch 版本时用命令行，别在界面开着的时候换（dll 会被占用）：

```bash
python app.py --install-cuda
python app.py --install-cpu
```

---

## 目录

```
./
├── app.py                 ← 壳。面板声明、动作、任务，全部在这里
├── src/dettato_gui/       ← 业务层，可以单独当库用
│   ├── engine.py            转写引擎（模型缓存、阶段回调、软取消 + 强停）
│   ├── env_check.py         环境自检与补齐（装依赖、换 torch、探源）
│   ├── weights.py           权重下载 / 离线导入
│   ├── updates.py           依赖更新检查
│   ├── config.py            配置与环境变量注入
│   └── midiviz.py           钢琴卷帘 SVG
├── velluwork/            ← 内嵌的框架（Python 侧，标准库）
├── web/                   ← 内嵌的前端（原生 HTML/CSS/JS，不需要构建）
├── models/                  权重（默认位置，不污染用户主目录）
├── output/                  MIDI / JSON 产物
├── app_settings.example.json   出厂配置：设备、路径、三个源、超时（入库）
├── studio.example.json         出厂启动设置：host / port / 上传上限（入库）
├── app_settings.json           本机配置（首次保存时生成，.gitignore 忽略）
└── studio.json                 本机启动设置（首次运行按模板生成，.gitignore 忽略）
```

`velluwork/` 和 `web/` 是从框架仓库原样拷来的，**不要在这里改**——改了下次同步就丢。
要改界面行为，去框架仓库改，再拷回来。

配置分两份：`*.example.json` 是出厂值，进版本库、可以当文档读；`app_settings.json` /
`studio.json` 是本机实际用的，写的是你自己的目录和端口，被 `.gitignore` 忽略。
`studio.json` 在首次运行时会按 `studio.example.json` 自动生成；`app_settings.json` 由
`src/dettato_gui/config.py` 的 `DEFAULTS` 兜底，第一次点「保存设置」时落盘。

---

## 界面上有什么

| 位置 | 面板 | 干什么 |
| --- | --- | --- |
| 顶部 | `notice` | 缺依赖/权重时才出现，带三个补齐按钮 |
| 左栏 | `checks` | 环境自检 9 项：python / uv / ffmpeg / torch / gpu / dettato / 权重 / 输出目录 / 磁盘 |
| 左栏 | `form:cfg` | 设备、输出目录、权重目录、三个源（HF / PyPI / 轮子）、超时重试 |
| 左栏 | `list:updates` | 依赖更新检查与全部更新 |
| 左栏 | `list:assets` | 四个模型的状态、体积、重新下载 / 本地导入 |
| 主栏 | `form:single` | 拖一个音频进来，或填路径，开始转写 |
| 主栏 | `form:batch` | 一个目录递归找音频，扫描后批量转 |
| 主栏 | `progress` | 整批进度 + 当前阶段 + 日志 |
| 主栏 | `results` | 每个文件一张卡：轨道表、钢琴卷帘、MIDI/JSON 下载 |
| 底部 | `console` | 终端。跑 `pip list`、`nvidia-smi`、`python -c "…"` 排障 |

左栏那四张卡默认收起（`collapse`），因为 1280×800 放不下——收起来一屏正好。
自检里一旦有红的会自己弹开。

---

## 改代码去哪

| 想改什么 | 改哪里 |
| --- | --- |
| 转写逻辑、模型加载、阶段划分 | `src/dettato_gui/engine.py` |
| 自检项、补齐动作、源探测 | `src/dettato_gui/env_check.py` |
| 界面上多一个输入框 / 按钮 | `app.py` 里对应的 `st.form(...)` |
| 结果卡片长什么样 | `app.py` 的 `_result_card()` |
| 面板摆在哪一栏 | `st.form(..., col="left"/"main"/"full")` |
| 终端默认执行什么 | `st.console(...)`，或 `con.on_run` 自己解析 |

**别把业务写进回调里**。`@st.job` 里的代码应该是「校验参数 → 调 engine」，
不是「在这里实现转写」。判断标准：删掉 `import velluwork`，那个函数还跑不跑得动。

---

## 说明

- 只监听 `127.0.0.1`，没有多用户、没有远程访问。
- 单任务：转写跑着的时候终端不能敲字（共用同一个任务槽，这是刻意的）。
- 批量转写是串行的，一次一个文件——显存和 CPU 决定的，不是界面限制。
- 终端不解析 shell 语法：管道、重定向、`&&` 都不支持，要这些请写成脚本再调用。

---

## 免责声明

这是一个非正式的、实验性的个人项目。作者在工作之余写着玩，没有经过完整的测试与审查，
接口和行为都可能变动。请当成玩具或参考，不要当作生产依赖。

本项目按「现状」提供，不附带任何明示或默示的担保，包括但不限于对特定用途的适用性、
准确性与完整性的保证。作者及维护者不对使用本项目所产生的任何直接或间接损失承担责任，
包括但不限于数据丢失、任务失败或第三方服务不可用造成的损失。

使用者应自行评估本项目是否适合自身场景，并自行承担使用风险。特别提示：

- 本项目可能调用外部服务、镜像源或第三方依赖，其可用性、内容与安全由各自提供方负责，
  不在本项目的控制范围内；
- 中断或异常退出可能留下未完成的状态，重要数据请自行备份；
- 本项目为个人维护的开源工具，不提供任何服务等级保证或技术支持义务。