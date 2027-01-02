# デプロイ (sg-ai-server-01)

`deploy/` 配下は本番 systemd unit の正本。ただし **動いている物の一次ソースは
`systemctl cat`**（過去に repo 内 unit のパスが実在しない状態で放置された前例が
あるため、必ず突き合わせる）。

## 構成

| unit | 役割 |
| --- | --- |
| `spirrow-prismind.service` | MCP サーバ本体。`--transport sse` で :8112 を**自分で** listen する |
| `spirrow-prismind-healthcheck.timer` | 2分ごとに `scripts/healthcheck.py` を実行 |
| `spirrow-prismind-healthcheck.service` | 上記の oneshot 実体。MCP レベルで詰まっていたら unit を restart |

多層になっているのは、それぞれ別の壊れ方を捕まえるため:

1. **プロセスが死ぬ** → `Restart=always`（SSE を自プロセスで持つようになったので、
   これが初めて意味を持つ。mcp-proxy 越しでは死ぬのが孫プロセスで発火しなかった）
2. **イベントループが固まる** → `WatchdogSec=60` + サーバ側からの `WATCHDOG=1` ping
3. **HTTP は応答するが MCP が壊れている** → healthcheck timer（`initialize` →
   `tools/list` まで実際に叩く）
4. **ループは生きているがツール worker が 1 本の呼び出しで塞がっている**（2026-09-14 型）→
   同じ healthcheck が `/health` の `tool_executor.busy_seconds` を読み、`--max-tool-busy`
   （既定 600 秒）を超えていたら unhealthy とする。ツールは呼ばないので、外部依存の障害が
   restart の連発にはならない

restart（と間引きで見送った分）の履歴は journal の `RESTART_EVENT` 行だけで、専用ファイルは無い:

```bash
journalctl -t prismind-healthcheck -g RESTART_EVENT
```

導入時の確認・journald の永続化・実機テストの手順は `deploy/RUNBOOK-t02-hang-probe.md`。

## 依存の反映（リリース枠に入れる）

**`[project].dependencies` を満たしているかは判定材料にならない。** 下限しか書いて
いないので、何年前に入れた版でも「満たしている」と答える。実際 2026-09-16 まで、
両リリース枠の venv は 2026-01-20 に入れたままの mcp 1.25.0 で動いていて、
どの検査も正常と答えていた。**正本は `uv.lock`**。

**この手順は毎回走らせる。`uv.lock` が前回リリースから動いていなくても省略しない。**
比べる相手は前回リリースではなく、**入れる先の枠の venv**。2 つの枠は交互に使うので、
待機枠の venv は前回リリースより古いままのことがある。実際 2027-01-01 のリリースでは、
前回（`94ac95c`）から `uv.lock` は動いていないのに、待機枠には `psycopg` が無かった。
venv が lock どおりなら pip は何も入れずに終わる。

抜けてもデプロイは成功と表示されうる。クライアントの初期化は最初のツール呼び出しまで
行われない ∴ `memory_server_type = "postgres"` で `psycopg` が無くても、起動・`/sse`・
`tools/list` は通り、ツールを呼んで初めて失敗する。

リリース枠（`releases/spirrow-prismind/<slot>`）の中で:

```bash
SLOT=/home/sgadmin/services/spirrow/releases/spirrow-prismind/<slot>   # 入れる先。絶対パスで

# lock をそのまま pip の形に落とす（--no-emit-project = プロジェクト自身は含めない）
# UV_CACHE_DIR は deploy agent の sandbox で ~/.cache が read-only なため
UV_CACHE_DIR=/tmp/uv-cache-deploy \
  uv export --frozen --no-dev --no-emit-project -o /tmp/prismind-req.txt

# 依存だけを入れる。hash 付きで出るので検証も同時に走る
"$SLOT/venv/bin/python" -m pip install -r /tmp/prismind-req.txt
```

### ★ `venv/bin/pip` を使うな — 生きている方の枠に入る

リリース枠の `venv/bin/pip` は **shebang が安定パス**
`#!/home/sgadmin/services/spirrow/spirrow-prismind/venv/bin/python3` になっている
（両枠とも）。∴ 待機枠の中で `venv/bin/pip install` と打つと、**インタプリタは
symlink をたどって live 枠の venv になり、依存が本番側に入る**。デプロイでやりたい
ことの正反対で、しかも成功して終わる。

`venv/bin/python` は pyenv のバイナリへの直 symlink で安定パスを経由しない ∴ 上のように
**枠の絶対パス + `-m pip`** で呼ぶ。入れた先は `sys.prefix` で確かめられる:

```bash
"$SLOT/venv/bin/python" -c "import sys; print(sys.prefix)"   # $SLOT/venv であること
```

入った後の確認:

```bash
"$SLOT/venv/bin/python" -m pip check                          # No broken requirements
cat "$SLOT/venv/lib/python3.11/site-packages/_spirrow_prismind.pth"
# -> /home/sgadmin/services/spirrow/spirrow-prismind/src （安定パスのままであること）
```

### プロジェクト自身は入れ直さない

`venv/.../site-packages/_spirrow_prismind.pth` は**安定パス**
`/home/sgadmin/services/spirrow/spirrow-prismind/src` を指していて、これは symlink を
倒すだけでコードが切り替わる仕組みの一部。**リリース枠の中で `pip install -e .` や
`uv sync` を走らせるとこれがスロット固有の絶対パスに書き換わる**（PEP 660 の
`_editable_impl_*.pth` になり、記録されるのは実行したディレクトリ）。

∴ 上の手順は `--no-emit-project` でプロジェクトを除外している。既存の `.pth` に触らない
ことが目的で、これは省略ではない。

`uv sync` を使わないのも同じ理由に加えてもう一つ: **uv sync で作った venv には pip が
入らない** ∴ `pip show` / `pip check` が使えなくなり、デプロイの検証手段とここの
確認手順が両方壊れる。

## 反映手順

```bash
cd /home/sgadmin/services/spirrow/spirrow-prismind

sudo cp deploy/spirrow-prismind.service /etc/systemd/system/
sudo cp deploy/spirrow-prismind-healthcheck.service /etc/systemd/system/
sudo cp deploy/spirrow-prismind-healthcheck.timer /etc/systemd/system/
sudo systemctl daemon-reload

sudo systemctl restart spirrow-prismind.service
sudo systemctl enable --now spirrow-prismind-healthcheck.timer
```

## 検証

```bash
# 1. unit が notify で上がっている（Type=notify なので READY=1 が来るまで activating）
systemctl is-active spirrow-prismind.service

# 2. node/npx が居なくなり、python が直接 socket を持っている
systemctl status spirrow-prismind.service | sed -n '/CGroup/,+3p'
ss -ltnp | grep 8112          # 127.0.0.1:8112 で python であること

# 3. MCP が実際に応答する（HTTP 200 だけでは不十分、これが本番で騙された点）
venv/bin/python scripts/healthcheck.py --url http://127.0.0.1:8112/sse
curl -s http://127.0.0.1:8112/health | python3 -m json.tool

# 4. タイマーが回っている
systemctl list-timers spirrow-prismind-healthcheck.timer
```

## ロールバック

```bash
sudo systemctl disable --now spirrow-prismind-healthcheck.timer
# 旧構成に戻す場合は ExecStart を npx mcp-proxy 版に戻し Type=simple にする
# （= 本 PR が直した障害モードごと戻ることになる点に注意）
sudo systemctl daemon-reload && sudo systemctl restart spirrow-prismind.service
```

## principal socket（Phase 2a、まだ有効にしない）

T-prismind-session-user-from-authenticated-principal の Phase 2a。Magickit
だけが `_meta` で principal を主張できる Unix socket
`/run/spirrow-prismind/principal.sock` を、TCP :8112 と並べて同じプロセスで出す。
TCP 側は 2b まで今の `unauthenticated-legacy` のまま。

**このリポジトリのコードが入っても、socket は有効にならない。**
`--principal-peer-uid`（env `PRISMIND_PRINCIPAL_PEER_UID`）を渡したときだけ listen する。
既定は未設定で、今の `spirrow-prismind.service` は渡していない。

有効にするのは 2a の deploy で、人の指示による（ADR-24）。前提は
spirrow-magickit/T-magickit-runs-as-dedicated-service-user（P）の preflight で、その中身は次のとおり。

- 専用アカウント `spirrow-prismind`（Prismind 用）と Magickit 用のアカウントがある
- group `prismind-principal` がある。メンバーは Magickit のアカウントだけで、
  これを primary group にするアカウントは無い
- unit を `User=spirrow-prismind` / `Group=spirrow-prismind` にし、
  `SupplementaryGroups=` と `RuntimeDirectory=` は付けない。
  `ExecStart` に `--principal-peer-uid <Magickit の uid>` を足す
- `deploy/spirrow-prismind-principal.tmpfiles.conf` を
  `/etc/tmpfiles.d/spirrow-prismind-principal.conf` として置き（この名前に揃える）、
  `sudo systemd-tmpfiles --create /etc/tmpfiles.d/spirrow-prismind-principal.conf` を実行する

Linux（`SO_PEERCRED`）でしか起動しない。起動時の検査は次の順で、どれかが外れたら起動しない（TCP 側も上がらず、READY も出さない）。

1. peer uid が未設定・0・自分の uid・`{{USER_SERVICES}}`（[[platform:infra-registry]]） の uid でない
2. ディレクトリが実ディレクトリで、所有者が自分の uid、group が `prismind-principal`、mode が `2750`
3. 同じディレクトリの `principal.lock` を `flock` で取る（取れなければ起動しない。
   別の Prismind が持っているときはそう出し、`ENOLCK` などほかの失敗は errno を出す）。
   そのうえで既存の `principal.sock` は、自分の uid の socket のときだけ消す
4. umask `0117` で bind し、socket が自分の uid・`prismind-principal`・`0660` であることを確かめる
5. listen

接続ごとに `SO_PEERCRED` を読み、Magickit の uid でない接続は HTTP を読む前に切る。

2a の受け入れは ACC-2a で、P に書く。項目は次のとおり。

- ディレクトリと socket の `stat`
- Magickit の uid からつながる
- `{{USER_SERVICES}}`（[[platform:infra-registry]]） からは `EACCES` で失敗する
- `spirrow-prismind` 自身からはつながるが、uid 検査で切られる
