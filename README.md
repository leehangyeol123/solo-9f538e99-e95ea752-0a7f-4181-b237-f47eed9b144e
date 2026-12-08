# 单 AP DFS 换频演练台

仓库扫码终端的单 AP 遇到雷达信号需要换频。本项目用 Flask 提供一个 24 拍 DFS
换频演练页：内置 **2 条 DFS 信道**（须 CAC）和 **1 条带宽较低的非 DFS 备用信道**，
自动搜索满足全部硬约束的换频安排，并在网页上逐拍回放。

## 业务规则

| 规则 | 实现 |
| --- | --- |
| 信道构成 | 2 条 DFS（每拍上限默认 60 包）+ 1 条非 DFS 备用（每拍上限默认 25 包，带宽更低，无需 CAC） |
| 起点 | 从一条“已通过检测”的 DFS 信道开始，第 1 拍即可发包 |
| CAC | DFS 信道须**连续 3 拍**完成 CAC 才标记为可用；监听中断（换监听目标/未安排监听）进度归零重计；已通过结果保持，遇雷达才作废 |
| 独立监听射频 | 主射频发包/换频的同时，每拍可对一条**空闲**（非主用、未禁用）DFS 信道做 1 拍 CAC |
| 遇雷达 | 从当拍起**禁用 4 拍**（当拍 + 随后 3 拍），CAC 进度与已通过结果一并作废，期满后重新做满 3 拍 CAC |
| 当前信道遇雷达 | 当拍必须换频，**换频占一整拍、该拍不发包** |
| 丢失口径 | 当拍计划发出但未发出的包（换频拍/停发拍/超信道上限部分）全部按丢失计 |
| 连续停发 | 连续零送达拍数不得超过页面设置的上限 |
| 末拍约束 | 第 24 拍必须发完当拍全部扫码包 |
| 优化目标 | 送达最大化 → 换频最少 → 最长停发最短 → 监听利用最高 |
| 无解 | 返回结构化卡点说明（末拍带宽不足、CAC 恢复窗口不够、停发上限冲突等） |

## 目录结构

```
.
├── app/
│   ├── app.py              # Flask 入口与 /api/plan、/api/health 路由
│   ├── engine.py           # 纯标准库核心引擎：参数校验 + 带备忘录 DFS 搜索 + 无解诊断
│   └── templates/
│       └── index.html      # 单页演练台：参数表单、逐拍回放、统计卡片
├── tests/
│   └── test_engine.py      # 19 个 unittest 用例（不依赖第三方库）
├── Dockerfile
├── docker-compose.yml
├── requirements.txt
└── README.md
```

## 用 Docker Compose 启动

```bash
docker compose up --build
# 浏览器打开 http://localhost:8000
```

容器以非 root 用户运行，自带 `/api/health` 健康检查；停止用 `docker compose down`。

## 本地运行（无需 Docker）

```bash
pip install -r requirements.txt
python app/app.py          # 默认 0.0.0.0:8000，可用 PORT 环境变量覆盖
```

## 自测

核心引擎只用 Python 标准库，单测无需安装 Flask：

```bash
python3 -m unittest discover -s tests -v
```

覆盖点：

- 默认 24 拍场景的硬约束（末拍全发、停发上限、丢失统计一致）
- 遇雷达强制换频、当拍零发包、4 拍禁用窗口、CAC 作废
- 第二条 DFS 须连续 3 拍 CAC 才能启用；监听中断进度归零
- 雷达打断已通过的 CAC、作废后重新检测
- 备用信道无需 CAC、其低带宽导致的驻留丢包
- 无解场景的卡点诊断（停发上限 0、末拍两 DFS 均禁用、同拍双雷达等）
- 参数校验（负包数、非法起始信道、越界雷达拍次、信道布局错误）

## HTTP 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/` | 演练台页面 |
| GET | `/api/default` | 默认表单参数 |
| GET | `/api/health` | 健康检查 |
| POST | `/api/plan` | 提交参数，返回逐拍安排或无解原因 |

请求示例：

```json
{
  "packets_per_beat": 50,
  "max_consecutive_idle": 2,
  "start_channel": 0,
  "channels": [
    {"name": "DFS-5250 (ch52)",  "is_dfs": true,  "cap": 60},
    {"name": "DFS-5570 (ch116)", "is_dfs": true,  "cap": 60},
    {"name": "备用-2412 (ch1)",   "is_dfs": false, "cap": 25}
  ],
  "radar_beats": {"0": [6], "1": [14]}
}
```

## 待补事项

- 当前环境未安装 Docker，Dockerfile/compose 仅做了静态核对，未实际构建镜像验证。
- 搜索加了 200 万节点保护上限，极端输入会触发截断并在响应中标记 `truncated`；
  目前实测各场景节点数均在数千以内，未触发过。
- 信道集合固定为 2 DFS + 1 备用（按需求内置），暂不支持自定义信道数量。
- 前端为无依赖原生 JS 单页，未引入前端框架与 E2E 自动化测试。
