# Dettato UI

给 [Dettato](https://github.com/kobimusic/dettato) 套的本地工作台：把录音转成**每种乐器一条轨 + 一条鼓轨**的 MIDI，同时管权重落地、CPU/GPU 切换和环境自检。目前只测试了 Windows 平台。

v2 换的是壳，不是引擎。同一个 `engine.run_batch()`、同一套权重管理、同一份配置，
界面从 1242 行 NiceGUI 换成 velluwork-kit 的协议面板，依赖里少了 NiceGUI 那一整串
（fastapi / uvicorn / socketio / pydantic …）。

| | v1 | v2 |
| --- | --- | --- |
| 界面 | NiceGUI（1242 行 `ui/app.py`） | velluwork 面板（`app.py` 约 600 行，一半是字段声明） |
| 依赖 | nicegui + 40 多个间接包 | 界面零依赖（标准库 + 一份原生 JS） |
| 业务层 | `src/dettato_gui/*` | **原样保留，一行没改** |
| 关页面 | 任务继续跑（v1 后期也做到了） | 同样继续跑，重开自动接上 |
| 终端 | 无 | 有（排障：`pip list`、`nvidia-smi`） |
| 断线 | 页面静止，看不出怎么了 | 顶部横幅「与服务断开 · 正在重连」 |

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
v2/
├── app.py                 ← 壳。面板声明、动作、任务，全部在这里
├── src/dettato_gui/       ← 业务层。和 v1 完全一致，可以单独当库用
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

左侧是纵向导航，右侧是当前导航项的内容；顶部那一条是进度/任务状态，手机上导航折成抽屉。

| 导航 | 面板 | 干什么 |
| --- | --- | --- |
| **工作 · 工作台** | `jobbar` / `progress` / `console` | 开始（单文件）、停止、强制停止；整批进度 + 日志；终端 |
| **工作 · 工作台** | `notice` | 缺依赖/权重时才出现，带三个补齐按钮 |
| 工作 · 转写结果 | `results` | 每个文件一张卡：轨道表、钢琴卷帘、MIDI/JSON 下载 |
| 转写 · 单文件 | `form:single` | 拖一个音频进来，或填路径，开始转写 |
| 转写 · 批量目录 | `form:batch` | 一个目录递归找音频，扫描后批量转 |
| 环境 · 运行设置 | `form:cfg` | 设备、输出目录、权重目录、三个源（HF / PyPI / 轮子）、超时重试 |
| 环境 · 环境自检 | `checks` | 环境自检 9 项：python / uv / ffmpeg / torch / gpu / dettato / 权重 / 输出目录 / 磁盘 |
| 环境 · 依赖更新 | `list:updates` | 依赖更新检查与全部更新 |
| 环境 · 模型权重 | `list:assets` | 四个模型的状态、体积、重新下载 / 本地导入 |
| 其他 · 高级设置 | — | 占位，暂未启用 |

**开始按钮**在工作台顶部，跨页取「单文件」和「运行设置」两块的当前值，不用先保存。
批量转写走「批量目录」页自己的「开始批量转写」。任务在服务端跑，刷新/关页面都不影响。

**保存**：每个设置页底部有「保存设置」，只存本页；顶栏那颗「保存全部设置」在任何页都能点，
一次把所有设置页的值存下来。改过未存的设置页，导航项上会挂一个小红点，顶栏保存键变主色。
设置存在 `app_settings.json`，和启动设置 `studio.json` 分开。

---

## 改代码去哪

| 想改什么 | 改哪里 |
| --- | --- |
| 转写逻辑、模型加载、阶段划分 | `src/dettato_gui/engine.py` |
| 自检项、补齐动作、源探测 | `src/dettato_gui/env_check.py` |
| 界面上多一个输入框 / 按钮 | `app.py` 里对应的 `st.form(...)` |
| 结果卡片长什么样 | `app.py` 的 `_result_card()` |
| 面板摆在哪一页 | `app.py` 里 `Studio(pages=[...])` 定义导航，`st.form(..., page="…")` 挂过去 |
| 改工作台那颗「开始」 | `app.py` 的 `st.jobbar(start=...)`，`from` 写跨页取值来自哪些面板 |
| 终端默认执行什么 | `st.console(...)`，或 `con.on_run` 自己解析 |

**别把业务写进回调里**。`@st.job` 里的代码只做两件事，校验参数，调 engine。
判断标准：删掉 `import velluwork`，那个函数还跑不跑得动。

---

## 说明

- 只监听 `127.0.0.1`，没有多用户、没有远程访问。
- 单任务：转写跑着的时候终端不能敲字（共用同一个任务槽，这是刻意的）。
- 批量转写是串行的，一次一个文件——显存和 CPU 决定的，不是界面限制。
- 终端不解析 shell 语法：管道、重定向、`&&` 都不支持，要这些请写成脚本再调用。

## 引用与致谢

- [Dettato](https://github.com/kobimusic/dettato) — 转写业务来自这个项目，这里只是套了层工作台。
- velluwork-kit — 界面与任务调度用的本地框架，随项目附带。
- [Bootstrap Icons](https://icons.getbootstrap.com/) — 界面图标，随框架本地打包。
