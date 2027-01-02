# 维护者与发布脚本

[English](README.md)

面向维护者的脚本：环境搭建、发布校验、密钥扫描、目录文档覆盖、两道抓取式响应门禁、
上游 schema 金丝雀、贡献者墙，以及一个需要显式启用的科学操作。它们都不是 Agent 的原生
Tool，`openai4s/` 下也没有任何模块会导入它们。

## 文件

| 文件 | 职责 |
| --- | --- |
| `sign_macos_bundle.py` | 先逐个签名 Resources 内的 Python 与科学库等 Mach-O，再签名外层 App。只有 Python 获得 JIT 与用户科学包加载所需的 entitlement；Developer ID 签名要求安全时间戳，`--sign -` 仅供本地演练。 |
| [`relocate_bundle_scripts.py`](relocate_bundle_scripts.py) | 在签名与打包前，将 Python console script 的解释器改为同目录的包内运行时。 |
| `notarize_macos_dmg.sh` | 给 DMG 签名，然后 `notarytool submit --wait`、staple、`stapler validate`、`spctl`。在联系任何 Apple 服务之前，对最小 Developer ID + 公证凭据集做 fail-fast 预检。默认单测从不访问公证服务，只覆盖凭据、ticket/digest 绑定与省略。release workflow 的 `macos_asset` 输入为 `notarized` 或 `omit`（默认 omit：不上传 preview DMG）。 |
| `bundle_contract.py` | 把「每个发出去的桌面包都必须满足什么」写在一处：预装包清单、只在运行时才暴露缺失的资源（Web UI、R worker、compute 模板）、精选 Skill 与固定 bioSkills 集合各自不可省略的数量下限、hash-based 字节码规则，以及凭据扫描。三个校验器共用它，理由和两个沙箱冒烟测试共用一份实现是同一个：两份拷贝迟早会漂移，直到某个平台悄悄不再检查别人还在检查的东西——而那个平台正是会把坏镜像发出去的那个。 |
| `capture_response_schemas.py` | 重新生成（加 `--check` 则是校验）[`docs/response-schemas.json`](../docs/response-schemas.json)。装上捕获后跑一遍离线套件，记录每条 route 真正返回了什么；从真实响应导出的 schema 不可能描述代码根本不会产生的响应，覆盖率也因此是量出来的数字而不是一句断言。`--check` 会在会打断客户端的变化上失败——字段被删、保证被撤、类型被放宽。仅仅增量移动的形状、以及新增或丢失覆盖的 route 会打印但不失败：捕获结果本身还取决于装了哪些可选 extra、以及某个平台跳过了哪些测试，而一道总在狼来了的门最后只会被人重新生成到失去意义。两种模式都会逐条列出没有任何离线测试触达的 route，因为光有一个覆盖率数字，谁也没法据此行动——而这份名单如今已经清空，`--check` 也就据此失败了：一条 route 不能再一边留在契约里、一边没有任何被冻结的形状，`/frames/<id>/admissions/<id>` 当年正是这样待了 43 个提交，那时这份名单只是被当成指标打印出来。整个产物还压在一条溯源规则上：凡是把某个服务换成 stub 的测试都必须挂 `stubbed_backend` marker，它会在该测试运行期间暂停记录器。少了它，stub 编造出来的 `{"ok": true}` 就会被当成这条 route 的真实契约发布出去——这是错误的溯源，比没有溯源更糟，因为读者会当真。 |
| `check_directory_readmes.py` | 本文件必须通过的那项 CI 检查。每个受维护目录都要有 `README.md` 和 `README_zh.md`，两者标题序列与表格行数一致，每个直属文件和子目录都以反引号形式出现过，相对链接在磁盘上确实能解析到。runtime/cache 目录、逐字节 fixture 与 Web vendor 资产不参与；固定版本的 `skills/bioskills/` 根目录及其边界文件仍受检查，只排除机械生成的配方后代目录。 |
| `check_css_tokens.py` | F-21：`openai4s/server/webui/style.css` 里 `var(--x)` 引用集减去 `--x:` 定义集必须为空。只用标准库、不联网。挂在 lint 作业的一个 step 上，同时也是本地 pre-commit hook。逐条报告缺失引用；未修的树还会打印 F-21 审计口径的 40 处硬 `--text-100`/`--text-300` 空洞。 |
| `extract_webui_contract.mjs` | F-01：机器扫描八个 `tests/browser_*.mjs` harness。把三份 E2E 兼容清单（裸 window 全局、`S` 字段读写面、DOM 选择器）写入 [`tests/webui-contract.md`](../tests/webui-contract.md)，并刷新 `tests/browser_smoke.mjs` 里的 `CONTRACT_GLOBALS` 逐名 `typeof` 前导。可重复运行、输出按名排序；`--check` 在任一文件漂移时失败，并点名被删掉的全局；`--self-test` 不需要 daemon。 |
| `container_smoke.sh` | 构建容器镜像，并验证 daemon 在里面真的能跑——这与「镜像构建成功」是两回事。它检查的是容器化专门坑过本程序的那些点：daemon 能否在无凭据下应答 `/health`、是否拒绝无凭据的 API 调用、是否接受自己铸造的令牌、是否以 uid 1000 运行、科学栈能否导入，以及收到 `SIGTERM` 是否以 0 退出。最承重的是重启那一项——它在 `SIGKILL` 之后往卷上强行写入一个会撞上的 pidfile，因为单例原先那套只看存活的判断，会让一个被杀掉的容器从此再也起不来。需要 Docker daemon；在笔记本上和在 CI 里跑的是同一份。 |
| `bundled_packages.txt` | 预装进每一个发出去的桌面包的科学栈，每行 `<pip 名> <import 名>`——即默认 `python.yml` 内核环境里可 pip 安装的超集（rdkit、scanpy、numba、umap、单细胞、化学信息学……）。跨平台的单一事实来源：两个构建脚本都按 pip 名安装，每个校验器都断言这些 import 是从包内解析的，所以既不会「装的」和「查的」漂移，也不会两个平台悄悄装了不同的栈。torch/fair-esm 以及 conda 专属的 R 与 bioconda 工具刻意不含。 |
| `make_app_icon.py` | 按品牌标识的实测几何——五个成键原子、中央终端方块、红色提示符 `>` 与光标条——用平面矢量图元重绘 `assets/app-icon-1024.png`，超采样后落到 Big Sur 图标网格上。该标识在仓库里只有 150px 的字形和 64px 的 favicon 两份位图，放大到 `.icns` 需要的 1024px 都会糊。仅开发用：依赖 Pillow，而 DMG 构建真正消费的是它提交进仓库的产物。 |
| `fold_remote.sh` | 在事先配置好的可信 GPU 主机上做 Protenix 单序列折叠，全程离线，不用 MSA。输出 `model.pdb`、`model.cif`、`confidence.json` 和 `plddt.csv`，再把一行 JSON manifest 和 base64 编码的交付物打到 stdout，调用方从日志里就能全部取回。需要显式启用。 |
| `import_bioskills.py` | 把经过审计并固定版本的 GPTomics/bioSkills checkout 确定性地转换到 `skills/bioskills/`：生成 561 个无目录冲突的 Skill，按 Codex 约定整理 `scripts/` 与 `references/`，补 OpenAI4S 只读/来源 frontmatter，并生成 SHA-256 manifest。脚本本身不联网；checkout 有未提交/未跟踪内容、commit 不符、Skill 数量变化、声明名重复或目标非空都会拒绝执行，而且导入字节直接读取固定 commit 的 Git object，不依赖平台过滤过的工作树。`--check` 会把已提交的目录树逐个文件重新算一遍哈希，让 manifest 真正成为一道闸，而不只是一句关于某个 commit 的声明。 |
| `installed_runtime_smoke.py` | 成品运行时科研冒烟（附录 B.4，场景版本 1）。`--bundle <tar.gz> --report <path> [--browser]` 把 Linux tarball 解包到名字含空格的临时目录，用隔离数据目录和随机 loopback 端口启动包内 daemon，跑冻结的十步场景：90 秒内 `/health` 返回 ok；访问令牌必须（带令牌 2xx、不带令牌 401）；执行解释器与导入的 `openai4s` 都在包内；两个 Cell 共享同一持久内核；CSV 经生产链成为不可变版本且读回字节与 SHA-256 一致；matplotlib 图被捕获为 PNG；同名改写后第一版字节不变且两版都可读；重启 daemon 后两版字节与摘要不变；最终停止不留下本次运行的任何进程。`--python <interpreter> --report <path>` 在已安装 wheel 的 venv 里跑同一场景（`figure` 为 `not_applicable`；`--artifact` 给出 wheel 以便报告携带其摘要）。`--self-test` 不启动 daemon，用合成响应证明每项判定都会拒绝错误形状。子进程环境会删除 `PYTHONPATH`/`PYTHONHOME`/`VIRTUAL_ENV`/`OPENAI4S_WEBUI`/API key/`OPENAI4S_LLM_*`；Notebook REPL 只对冒烟进程启用、更新器离线；F16 时限（90/60/120/30 秒、总计 420 秒）失败即停，报告为有界、已脱敏的附录 B.4 文档。带 `--browser` 时最后一项检查会在真实浏览器里打开被捕获的确切版本（[`tests/browser_bundle_smoke.mjs`](../tests/browser_bundle_smoke.mjs)），由 `OPENAI4S_BROWSER_URL`/`OPENAI4S_DATA_DIR`/`OPENAI4S_SMOKE_EXPECT` 驱动，受同一个 120 秒浏览器预算约束；只有没有浏览器的环境才会记 `not_run`。接入 release job 的 Verify 之后/Receipt 之前、夜间 `linux-bundle-smoke`，以及 `release_pipeline.py` 的 wheel 冒烟。 |
| `source_secret_scan.py` | 扫描发布源码树里形似凭据的内容，失败即拒绝。它只打印检测器名、路径和行号，绝不回显匹配到的值。`.npmrc` 的文件名豁免仅接受注释、空行以及使用固定字面值的 `engine-strict` / `audit-level` 策略设置；其他键、值或语法需要审查。零依赖：候选文件由 git 挑出，git 不可用时（例如解包后的源码归档）退回到确定性的文件系统遍历。 |
| `update_contributors.py` | 重建 Community Contributors 墙。用仓库自己的 token 从 GitHub API 拉取 commit 贡献者，追加一份维护中的、已公开署名的非 commit 贡献者名单，把每个头像裁成圆形 PNG 写入 `.github/contributors/`，再改写两份根 README 中 `CONTRIBUTORS` 标记之间的区块。同时根据磁盘上最终保留的 PNG，同步头像目录中英双语 README 内带标记的文件表。需要 Pillow。 |
| `describe_macos_image.py` | 挂载构建好的 `.dmg`，在旁边写两份佐证：从 `codesign` 读出的签名 authority 链，以及镜像里真正内嵌的运行时的包清单。发布暂存作业跑在 Linux 上、两样都拿不到，所以这份证据必须在构建镜像的那台机器上产生并随镜像一起走——没有它，发布闸门只能退回去读「签名身份变量是否非空」，而 ad-hoc 签名的镜像同样满足这一条。 |
| `release_gates.py` | 发布质量门禁的唯一权威清单，由 `run_quality_gates.py`（负责执行）与 `release_pipeline.py`（要求收据与之完全一致）共同导入。此前生产方私有持有这份列表，而消费方只比较退出码，因此一份只有两行、把 `pytest` 的命令写成 `["pytest"]` 的收据也能通过 staging。现在校验是精确匹配：缺失、重复、未知或被替换命令的 gate，以及不同的 schema 版本和不同的 manifest 摘要，都会硬失败。同时承载 check-suite 证明——浏览器矩阵、Python 支持矩阵与真实 Linux private-PID Python/R 中断冒烟都由 GitHub 自身、绑定到发布 `head_sha` 的 check run 证明并记录 run id，而不是重新执行一遍。hosted runner 上的中断冒烟会明确放行 raw network，因此它只证明 PID 信号目标与持久化，不代表更宽的 Linux egress 边界。 |
| `release_receipts.py` | 构建收据与 staging 证明，以及构建 job 调用的 CLI。构建收据把某个 job 的产物绑定到被冻结的源码 SHA，并记录构建机的 OS/架构/解释器，因此 staging 能够检查 wheel 与 DMG 是否来自同一个提交——此前每个 job 各自 checkout 可变 tag，没有任何东西做过比较。schema 3 还要求 Linux 收据携带附录 B.4 的运行时冒烟（`runtime_smoke`），绑定 tarball 自身摘要并规范化为十项冻结检查（全部 `passed`，含 `figure` 与 `browser_open`）；旧 schema 的收据仍是可读 JSON，但无法满足这道门禁。staging 证明记录了被暂存资产的精确集合与摘要，并通过 workflow 制品通道传递，因为 `step_publish` 此前是拿 draft 自己的 `SHA256SUMS` 去重新校验 draft：这是一份自我担保的文件，任何能替换资产的人都能在同一动作里把它一起替换。 |
| `capture_response_contract.py` | 配套的另一道门，问的是另一个问题：`capture_response_schemas.py` 冻结的是测试恰好触发到的那些 JSON body 的**形状**，而它冻结的是每条 route 究竟给出**哪一类**回答——json、stream、redirect、binary 还是空——以及配的是哪些状态码。它不会重跑测试套件，而是把清单里的每条 route 不带参数地直接打到真实 handler 与真实 Store 上，于是大多数返回 4xx，而这正是重点：错误响应同样是一种承诺，一条根本驱动不起来的 route 会以「条目缺失」的形式暴露，而不是变成一个填满空值的条目。清单里那种连自身具体化都路由不到的条目会被单独点名，绝不计入覆盖。[`docs/response-contract.json`](../docs/response-contract.json) 是抓取出来的，不是手写的，理由和它的搭档一样：手工维护的一份「这些 route 是流式的」清单，只在写下它的那天是对的，之后就会悄悄变错。抓取时会在临时数据目录里把 `OPENAI4S_SECRET_STORE` 钉成 `plaintext`，因为 `/search/config` 要读凭据，而 `auto` 解析到的是**执行抓取那台机器**上有什么——有钥匙串的笔记本会把这条 route 冻进去，两样都没有的 runner 会跳过它，于是这份产物在除了生成它那台机器之外的所有机器上都显得过期。它还在 `response_capture.drive_process_config` 里驱动，并在其中关闭 runner：turn 会解析进程全局的 config，否则会退回到 `~/.openai4s`，于是每次本地运行都会新建并迁移开发者真实的数据库。 |
| [`build_bioskills_area_index.py`](build_bioskills_area_index.py) | 按 `bio-<area>-` 前缀把 `skills/bioskills/` 的全部成员分组，写入 `openai4s/judgment/templates/bioskills_areas.json`（label、≤200 字描述、成员列表、manifest SHA-256）。确定性：同样的输入永远得到同样的 JSON。 |

## 子目录

| 目录 | 职责 |
| --- | --- |

## 在架构中的位置

发布与安全脚本是从控制平面外部检查它的，它们本身不属于控制平面。`fold_remote.sh` 同样
不是通用的部署保证：已注册的远程科学服务仍然要自己做 capability 检查，并在所需的远端
安装不可用时返回明确的错误。
