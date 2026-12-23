# Backup Manager v0.7.1

集中维护的 SQLite 备份、恢复与 Docker Compose 管理工具。每个服务目录只维护一个备份配置 `.backup.yaml`，通过统一 HTTP 入口执行；运行库、快照、Compose 文件和 Git 凭据由服务本身提供。

支持 Linux / macOS、Python 3.10+、Git 2.25+ 和 Docker Compose v2。Python 依赖见 `requirements.txt`。`vacuum` 方法需要 SQLite 3.27+；较旧的 SQLite 可使用 `backup_api`。

## SQLite 快照去重

v0.7.0 默认对每个数据库启用 `sqlite_header`，已有配置可直接使用。`backup` 仍然生成完整临时快照并检查必需表和 `quick_check`，随后按 1 MiB 分块比较。复用时保留原文件和修改时间，其他文件仍会正常参与 Git 备份。此功能不清理历史，也不会忽略审计表、时间戳或任何业务字段。

| `databases[].dedup.mode` | 复用条件 |
| --- | --- |
| `sqlite_header` | 内容相同，或仅偏移 24–27 和 92–95 的计数器有差异。后一种情况下要求每份文件内两个计数器相等，旧快照也通过独立校验 |
| `binary` | 所有字节相同 |
| `"off"` | 每次替换，沿用 v0.6.0 行为 |

```bash
python3 backup.py --repo /path/to/service diff
python3 backup.py --repo /path/to/shared --profile tcsg diff
python3 backup.py --repo /path/to/shared --profile tcgz diff --details
```

`diff` 按当前配置预演数据库备份，使用仓库锁和系统临时目录，不替换快照，不执行 Git 同步或部署。有依赖时逐仓库分析。发现差异仍返回 0，操作失败返回非零。需要预留单份临时快照的空间。

日志中 `action=reuse` 表示可以复用，`action=replace` 表示需要写入。`identical` 为字节相同，`sqlite_header_only` 为仅计数器不同。`DIFF PLAN` 汇总预计数量，`BACKUP SUMMARY` 汇总实际数量。

v0.7.1 把文件头变化细分为 `page_size_changed`、`schema_changed`（schema cookie）、`user_version_changed`、`page_count_changed`、`freelist_changed`（空闲页链表头或数量）和其他 `header_changed`。快速比较只报告足以决定替换的一个原因，正文也可能有变化。`freelist_pages` 给出前后空闲页数。去重条件保持不变。

`diff --details` 额外扫描旧快照和新生成的临时快照，沿用数据库超时。`PAGES` 包含页数、变化页数（含文件头和增减的页）及新快照空闲页比例。页大小不同时标记 `incomparable`。`SCHEMA` 比较 `sqlite_master` 中的对象定义。`TABLE` 仅输出表名和新增、删除、更新数量或表状态，不打印记录值。表定义变更、虚拟表或无法读取的表分别标记为 `schema_changed`、`skipped_virtual` 或 `unavailable`。缺少旧快照或旧快照为链接时仅报告替换原因。

逐表比较优先使用声明为非空的主键，否则使用 `rowid`。重排 `rowid` 或变更主键会影响统计。排序和全表扫描可能增加临时磁盘与 CPU 开销，仅在显式指定 `--details` 时执行，统计不参与去重决策。

## 多台机器共用一个分支

v0.6.0 支持按机器选择 `profiles`，用 `git.include` 指定写入范围。完整示例见 `examples/multi-host/.backup.yaml`。每个目录只能有一个写入方。根目录的 `.backup.yaml`、`.gitmodules` 和 `.gitignore` 由管理员单独维护。

```yaml
version: 1
git:
  scope: include
  branch: master
  sync: {strategy: isolated, retries: 3}
deploy: {enabled: false}
profiles:
  tcgz:
    git:
      include: [.vps/tcgz/, .backup-snapshots/tcgz/]
      message: 'backup: tcgz'
  tcsg:
    git:
      include: [.vps/tcsg/, .backup-snapshots/tcsg/]
      message: 'backup: tcsg'
```

```bash
python3 backup.py --repo /srv/services_data --profile tcgz check
python3 backup.py --repo /srv/services_data --profile tcgz backup
BACKUP_MANAGER_PROFILE=tcsg bash service.sh --repo /srv/services_data backup
```

命令行优先于 `BACKUP_MANAGER_PROFILE`。在 systemd 中可设置 `Environment=BACKUP_MANAGER_PROFILE=tcgz`。启用 `profiles` 后必须明确指定有效名称，不自动猜测主机名。每个 profile 单独声明 `databases`、`dependencies` 和 `git.include`，可覆盖公共 `git`、`git.sync`、`restore`、`deploy` 设置。子模块按自己的配置独立备份。

`include` 接受相对于仓库根目录的文件或目录，按路径分量匹配，递归包含新增、修改、重命名和删除。快照必须在白名单内，忽略快照会导致备份失败。声明的依赖自动加入白名单。跨 profile 的路径不得重叠。工具跳过多硬链接文件及指向范围外的软链接。白名单内的 `.env`、证书、密钥仍可能被提交，应在上线前核对权限和忽略规则。**目录缺失可能被识别为删除**，请确保挂载已就绪，避免在稀疏检出中运行。

| `git.sync.strategy` | 行为 |
|---|---|
| `strict`（默认） | 远端领先或分叉时停止，保留旧版行为。 |
| `ff-only` | 允许快进本地分支，会更新工作区。已跟踪文件有改动、受保护路径有更新或历史分叉时停止。避免用于在线挂载目录。 |
| `isolated` | 要求 `scope: include`。基于远端提交和临时索引生成备份，正常推送，不执行 pull、checkout 或强推。适合多个独立目录共用一个分支。 |

### 隔离模式的运行与恢复

1. 首次运行以本地 `HEAD` 为基准。本地提交必须已发布，远端与本地索引都不能跟踪运行库。先协调各机器，在受控环境发布配置与索引迁移。不要直接把移除数据库的提交拉取到在线服务目录。
2. 后续以 `refs/backup-manager/<profile>/<remote>/<branch>/verified` 为基准。远端改动涉及本机范围或历史被重写时停止。其他目录的并发提交可重新获取并重试，`retries` 默认为 3，范围为 0 到 10。推送后检查提交祖先关系及本机范围。`pending` 用于恢复推送已成功、校验未完成的中断。
3. 本地分支和原暂存区保持不动。工作区仍会写入配置的快照和任务锁，`git status` 可能长期显示本机修改和分支落后。隔离模式按当前文件内容生成提交，使用 `git commit-tree`，不运行普通 `git commit` 钩子。不要用 `git reset --hard` 清理这些差异。可用 `git show --stat refs/backup-manager/tcgz/origin/master/verified` 查看已验证版本。
4. 出现范围冲突时，在独立克隆中比较远端和本机数据，核实并保留需要的版本后再建立新的同步基准。不要直接删除状态引用绕过检查。恢复时从已验证的远端提交建立新检出，按需初始化子模块，并指定 profile 执行 `restore --dry-run`。隔离模式不会自动把其他主机的更新同步到本机。

## 多仓库依赖备份

从 v0.5.0 起，每个仓库可以通过 `dependencies` 按顺序列出直接依赖的 Git 子模块。路径相对于当前仓库根目录，必须是已提交、已初始化的子模块。每层都需要自己的 `.backup.yaml`，并在配置的分支上工作。独立仓库可分别设置定时任务。

例如在 `ignis_data/.backup.yaml` 中配置以下内容。

```yaml
version: 1
dependencies: [vaults/blog-md]
git: {scope: all, branch: master, message: 'backup: Ignis'}
deploy: {enabled: true, compose_file: docker-compose.yaml}
```

在 `vaults/blog-md/.backup.yaml` 中声明下一层。

```yaml
version: 1
dependencies: [.obsidian]
git: {scope: all, branch: zh, message: 'backup: vault [skip ci]'}
deploy: {enabled: false}
```

在 `vaults/blog-md/.obsidian/.backup.yaml` 中配置叶子仓库。

```yaml
version: 1
git: {scope: all, branch: master, message: 'backup: Obsidian'}
deploy: {enabled: false}
```

从根目录执行 `backup` 即可。工具锁定整棵依赖树，预检所有仓库，再依次推送 `.obsidian`、`blog-md`、`ignis_data`。推送后核对远端分支，提交父仓库前检查子模块指针。`scope: paths` 也会自动包含已声明的子模块。请核对各仓库的忽略规则，避免将凭据、缓存或私有笔记提交到不合适的远端。

任何一步失败都会停止，已成功推送的提交保留，修复后可重新执行。远端领先或分叉时需要手动同步。`check` 递归校验配置和数据库，纯 Git 仓库不使用 `check --strict`。`restore`、`up` 和 `down` 仅作用于当前仓库。恢复时先执行 `git submodule update --init --recursive` 检出备份版本，恢复自动备份前确认每层分支与配置一致。普通子模块检出通常处于 detached HEAD。

## 单个服务的配置

在服务目录放置 `.backup.yaml`：

```yaml
version: 1

databases:
  - type: sqlite
    source: data/app.db
    snapshot: backups/app.db
    method: vacuum               # vacuum 或 backup_api
    dedup: {mode: sqlite_header} # 可选，默认 sqlite_header
    required_tables: [items]     # 可选，按实际表名填写，区分大小写
    timeout_seconds: 300         # 每个数据库备份的 SQLite 操作时间预算
    restore_mode: '0600'
    # restore_uid: 1000          # 按容器实际运行身份设置
    # restore_gid: 1000

restore:
  policy: if_missing

git:
  enabled: true
  scope: paths                   # paths（默认）、all 或 include
  remote: origin
  branch: master                 # 必须与服务仓库当前分支一致
  message: 'backup: snapshot'
  paths:                         # 额外提交的确切文件，可省略
    - docker-compose.yaml

deploy:
  enabled: true
  compose_file: docker-compose.yaml
```

所有路径相对于服务目录。默认 `git.scope: paths` 时，快照文件和 `.backup.yaml` 自动列入暂存候选，`git.paths` 只需列额外文件；旧配置重复列出快照和配置文件也兼容。该列表不接受未被忽略的目录、通配符、Git pathspec 或源数据库及其边车文件；已经被忽略的目录直接跳过。

如果希望备份时一并提交服务仓库的全部变更，在现有 `git` 配置段中设置：

```yaml
git:
  scope: all
```

`all` 模式包括新增、修改、删除、重命名和已有暂存内容，按工作区的当前内容提交，不受 `git.paths` 列表限制。仍按忽略规则过滤；被忽略的暂存内容不会提交，也不会被清除。请通过 `.gitignore` 排除不需要提交的 `.env`、密钥和其他本地文件。省略 `scope` 或设为 `paths` 即恢复原来的范围。

非隔离模式根据 `source` 自动维护 Git 本地的 `.git/info/exclude` 生成块，忽略源库、WAL/SHM/journal、任务锁和自身临时文件，保留用户原有规则。隔离模式在暂存前过滤运行文件，不写入本地排除规则。如果运行数据已经被 Git 跟踪，工具会停止并要求手动处理，不会自动删除已有跟踪记录。

所有候选路径都先按 Git 当前忽略规则过滤，包括 `.gitignore`、本地 exclude、全局忽略规则及 `!` 例外规则。匹配忽略规则的文件和目录会输出 `GIT: SKIP ignored path`，不会强制暂存或因此中断任务；其余精确文件路径通过 NUL 路径列表交给 `git add -A` 暂存，不使用 `-f`。

所有模式都会排除配置中的运行数据库、WAL/SHM/journal、任务锁和工具临时文件，即使其他忽略规则把它们重新放行也不会提交。源数据库的软链接和硬链接别名也会排除。`all` 模式通过 Git 枚举候选文件，再传入以 NUL 分隔的路径列表，支持特殊文件名和大量文件，不递归强制加入目录。

忽略规则也会阻止工具更新已经跟踪的候选文件，但不会自动从 Git 删除其历史或跟踪记录。被忽略的快照仍可在本地生成，**不会提交到 Git**；请让需要远端备份的快照路径通过你的忽略规则。如果全部候选路径都被忽略，本次不创建提交，但仍会尝试推送已有的待推送提交。

只有备份需求时，可以设置 `deploy.enabled: false`；不使用 Git 时设置 `git.enabled: false`。配置中错误的类型、重复 YAML 键、未知字段及文件路径冲突会在执行前被拒绝。

完整示例见 `examples/memos/.backup.yaml` 和 `examples/linkding/.backup.yaml`。应用数据库位置、Compose 挂载和容器 UID/GID 需要按实际服务核对。

可将 `examples/run_backup.sh` 复制到 `.backup.yaml` 所在目录，用 `bash /path/to/service/run_backup.sh` 定时执行。脚本先切换目录，下载成功且内容非空后才启动备份。

## 通过 curl 执行

Debian/Ubuntu 最小安装环境建议先安装系统 PyYAML，启动器会直接使用它，无需创建虚拟环境：

```bash
apt-get update && apt-get install -y python3-yaml
python3 -c 'import yaml; print(yaml.__version__)'
```

如果希望由启动器管理虚拟环境，先安装与当前解释器匹配的 venv 包，例如 Python 3.13 使用 `python3.13-venv`。缺少 ensurepip 时，失败的创建操作可能留下只有 Python、没有 pip 的缓存目录；修复后的启动器会探测并重新创建不完整的环境，无需手动删除缓存。系统安装 `python3-yaml` 也可以直接绕过这种残留环境。

修改推送到中央仓库后，可直接使用 Raw 入口：

```bash
cd /srv/my-service
curl -fsSL https://raw.githubusercontent.com/ahzknarf/backup_manager/master/service.sh | bash -s -- backup
```

启动器默认从实际仓库 `ahzknarf/backup_manager` 的 `master` 分支读取开发清单。所有命令都可以通过 `bash -s --` 传入：

```bash
# 在服务目录内执行；URL 为下一节启用 Pages 后的入口
curl -fsSL https://ahzknarf.github.io/backup_manager/run | bash -s -- check
curl -fsSL https://ahzknarf.github.io/backup_manager/run | bash -s -- check --strict
curl -fsSL https://ahzknarf.github.io/backup_manager/run | bash -s -- backup
curl -fsSL https://ahzknarf.github.io/backup_manager/run | bash -s -- restore --dry-run
curl -fsSL https://ahzknarf.github.io/backup_manager/run | bash -s -- restore
curl -fsSL https://ahzknarf.github.io/backup_manager/run | bash -s -- up
curl -fsSL https://ahzknarf.github.io/backup_manager/run | bash -s -- down

# 可以从任意目录指定服务位置；全局选项放在子命令之前
curl -fsSL https://ahzknarf.github.io/backup_manager/run | bash -s -- --repo /srv/my-service --lock-timeout 30 backup

# 修复升级期间要求读取并验证在线版本，更新失败时禁止回退到旧缓存
curl -fsSL https://ahzknarf.github.io/backup_manager/run | bash -s -- --require-update backup

# 网络较慢时延长启动器内部的连接/读取超时；默认会尝试 3 次
curl -fsSL --retry 3 https://raw.githubusercontent.com/ahzknarf/backup_manager/master/service.sh | BACKUP_MANAGER_DOWNLOAD_TIMEOUT=60 bash -s -- --require-update backup
```

`check` 校验配置和已有数据库。`check --strict` 要求至少配置一个数据库，所有快照存在，快照和已有源库都包含表并通过 SQLite 校验。启用 Git 时还会检查快照是否被忽略或排除，启用部署时要求 Compose 文件存在。源库缺失但快照完好可通过检查，孤立边车文件会使检查失败。严格检查只判断本地状态，不能证明远端已收到快照。

从 v0.4.0 起，`required_tables` 可防止选错库。备份时先在临时快照中核对表名，缺表就保留该库旧快照并取消 Git 提交。检查和恢复也会核对表名。未配置时普通备份对无表的库仅告警。旧版引擎会拒绝未知字段，请先升级引擎再添加此项。

示例中的 UID/GID 取自实际部署，使用前请核对宿主机上数据库的属主和服务进程身份。恢复只设置数据库文件属主，数据目录也必须允许服务用户写入，以便 SQLite 创建 WAL 等文件。Linkding 示例使用 `tasks.sqlite3`，请核对实际打开的文件。定时运行 `curl | bash` 时应启用 `set -euo pipefail` 并先切换到脚本所在目录，避免下载失败被误报为成功。

`restore` 只恢复缺失的源库，保留已有文件。`up` 先检查部署开关和 Compose 文件，再恢复缺失数据库并执行 `docker compose up -d`。`down` 保留 Docker volumes。禁用部署时，`up/down` 都会在修改数据之前退出。

`curl | bash` 会执行远程入口脚本，入口发布源需要可信；清单中的 SHA-256 校验保护下载完整性，不替代发布源的信任或签名验证。入口获取失败时，外层调用方还应通过 `pipefail` 检测 curl 的失败状态。

## 发布短入口

仓库提供 `.github/workflows/pages.yml`，由手动运行工作流或推送 `v*` 标签触发。它先运行测试并核对清单，再生成和部署仅含启动器、清单的 Pages 站点。

1. 将修改提交并推送到这个仓库。
2. 在 GitHub 仓库的 **Settings → Pages → Build and deployment → Source** 选择 **GitHub Actions**。
3. 在 **Actions → Publish backup launcher → Run workflow** 发布已经提交的版本。
4. 发布成功后使用 `https://ahzknarf.github.io/backup_manager/run`。本地存在工作流文件并不代表该地址已经上线。

发布出的 `run` 自动从同一站点获取 `stable.json`；清单固定到该次发布的完整 Git commit URL，并校验 `backup.py` 的 SHA-256，避免脚本和清单在分支更新期间不一致。源码 Raw 入口使用的是开发清单；稳定节点建议使用 Pages 入口。

如果有自己的域名，在 Pages 设置中配置自定义域名、DNS 和 HTTPS，再重新运行发布工作流。工作流会根据 Pages 实际站点地址生成清单入口。例如配置完成后可以使用：

```bash
curl -fsSL https://bk.example.com/run | bash -s -- backup
```

`bk.example.com` 是示意域名。也可通过现有 HTTPS 服务反向代理 `/run`；如果只是把 GitHub 入口重定向到短域名，它仍会使用原入口内的清单地址。DNS CNAME 到 Raw 主机本身不能完成 HTTPS 与路径映射。

## 缓存、离线与更新

启动器先准备 PyYAML：优先使用当前 Python 已有的依赖，其次复用缓存 venv 中可正常导入的依赖。需要安装时，会先确认缓存解释器是虚拟环境且有可用的 pip；缺失或不完整时，重新执行 venv 创建，再安装固定的 `PyYAML==6.0.3` 并验证导入。如果创建失败，会显示系统依赖安装命令，不会直接向缺失 pip 的环境安装包。本地模式不会安装依赖。

每个清单地址使用独立缓存；引擎以 SHA-256 命名，不会覆盖正在执行的旧版本。只有清单字段、下载文件哈希和 Python 语法全部通过校验后，才原子更新当前清单，同时保留上一可用版本。清单下载失败、更新文件缺失、哈希不符或缓存损坏时，尝试使用已经验证的当前版本或上一版本；没有任何可验证版本则退出。

启动器会在执行前输出实际选择的版本和完整 SHA；回退警告也会标明缓存版本。排查“新版修复没有生效”时，请核对这行日志。使用 `--require-update` 可禁止更新失败后的回退；它要求成功读取在线清单并取得或复用与该清单一致的已验证引擎，不能与 `BACKUP_MANAGER_OFFLINE=1` 同用。

内部下载默认等待网络连接/读取 30 秒，最多尝试 3 次；超时、传输中断及 HTTP 408/429/500/502/503/504 会重试，404 等永久错误、非法内容和校验失败不会盲目重试。外层 curl 的超时设置不影响启动器内部下载，可用下列环境变量单独设置。

| 环境变量 | 用途 |
| --- | --- |
| `BACKUP_MANAGER_MANIFEST_URL` | 覆盖中央清单地址，必须是 HTTPS |
| `BACKUP_MANAGER_CACHE_DIR` | 公用缓存目录，默认 `~/.cache/backup-manager` |
| `BACKUP_MANAGER_OFFLINE=1` | 使用已验证缓存，不下载清单、引擎或 pip 包 |
| `BACKUP_MANAGER_DOWNLOAD_TIMEOUT` | 内部下载连接/读取等待上限，默认 30 秒，范围大于 0 且不超过 300 |
| `BACKUP_MANAGER_DOWNLOAD_ATTEMPTS` | 内部每个 URL 的最大尝试次数，默认 3，范围 1–10 |
| `BACKUP_MANAGER_LOCAL` | 使用指定的本地 `backup.py`，跳过远程分发与依赖安装 |

首次运行需要网络和可用的 Python venv/pip。`curl` 获取入口本身需要网络；离线时需执行集中安装的 `service.sh`，或直接用相应 Python 调用已缓存的引擎。不同清单地址的缓存互不借用；从旧版缓存结构升级后需要先联网初始化一次。

任务级锁位于服务目录 `.backup-manager.lock`，覆盖检查、备份、Git、恢复和 Compose 操作。默认遇到重叠任务立即失败，可用 `--lock-timeout` 等待。锁文件是自动生成的运行文件，正常退出后仍保留，请勿删除正在使用的锁文件。

## 本地开发与发布校验

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m unittest discover -s tests -v
bash -n service.sh

# 修改 backup.py 后更新开发清单版本、URL 与 SHA
.venv/bin/python scripts/release.py manifest
.venv/bin/python scripts/release.py manifest --check

# 本地调用服务目录，不下载远程工具
.venv/bin/python backup.py --repo /srv/my-service check
BACKUP_MANAGER_LOCAL="$PWD/backup.py" PATH="$PWD/.venv/bin:$PATH" bash service.sh --repo /srv/my-service backup

# 构建已提交版本的 Pages 产物；输出目录必须为空
.venv/bin/python scripts/release.py pages --base-url https://ahzknarf.github.io/backup_manager --output dist
```

`backup.py` 的 `VERSION` 是发布版本来源；新增功能时更新它，然后运行 `manifest` 命令。CI 会核对仓库中的 `stable.json`，避免忘记更新 SHA。Pages 构建还会拒绝引擎或启动器与指定提交不一致的工作区，防止未提交代码被错误标记为旧提交。

测试使用临时 SQLite、本地 Git bare 仓库和模拟下载；Docker 状态通过命令结果模拟，测试不会启动或停止生产容器。覆盖路径碰撞、WAL 数据、超时、任务锁、恢复竞态、Git 失败重试、缓存回退和发布产物。

## 备份与恢复边界

- 目前覆盖 SQLite、Git 和 Compose；PostgreSQL、MySQL、附件目录、匿名 volume、加密密钥、PVE 调度尚未实现，需要单独备份。
- SQLite 热备份包含已经提交的 WAL 数据；快照必须是独立数据库，存在 WAL/SHM/journal 边车文件时拒绝替换或恢复。
- `timeout_seconds` 限制单库备份的 SQLite 工作和锁等待；文件系统 I/O、fsync 或内核阻塞不属于可精确中断的时间预算。
- Git 在创建快照前检查分支、运行库跟踪状态和远端历史，默认拒绝自动合并远端领先或分叉，也拒绝未解决的 Git 冲突。默认 `paths` 模式还拒绝既有暂存内容。
- 非隔离模式使用独立暂存索引，并占用 Git 标准 index lock。暂存或提交失败保留原索引。`all` 和 `include` 成功后仅同步已处理路径，保留被排除文件的原暂存内容。提交成功而推送失败时，下次任务会重推已有提交。进程被强制终止后若残留 Git index lock，需要先确认无 Git 进程，再人工处理。
- 恢复使用原子、不覆盖目标的链接操作；容器运行、暂停、重启、状态未知或查询失败时拒绝恢复。`deploy.enabled: false` 的手动恢复由调用者确保数据库没有被其他进程使用。
- 多个数据库分别快照，未实现跨库全局一致性；部分备份失败时不提交 Git，但已经成功生成的快照会保留。多个数据库恢复也不是整体事务，需做真实的恢复演练。
- SQLite `quick_check` 验证结构完整性，不验证应用业务内容。Git 备份保留历史数据，仓库应私有并配置恰当的访问权限、容量管理和无交互认证。
