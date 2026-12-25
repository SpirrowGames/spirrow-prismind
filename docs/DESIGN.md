# Spirrow-Prismind 設計書

> 複数の情報源から知識を統合し、コンテキストに応じて必要な情報を分離・提供するMCPサーバ

---

## 概要

### プロジェクト名
**Spirrow-Prismind**（スパイロウ・プリズマインド）

### コンセプト
- 複数の情報源（Google Drive, RAG, MCP Memory Server）を統合管理
- 「どこに保存するか」を意識せずに知識を蓄積・取得
- セッション開始/終了で自動的にコンテキストを引き継ぎ
- **ユーザーが思考に集中できる環境を提供**

### 解決する課題
1. 情報の分散（複数ストレージに散らばる）
2. コンテキストウィンドウの圧迫
3. 環境間のバージョン差異
4. 知見の保存先判断の迷い
5. セッション切り替え時の情報引き継ぎ
6. プロジェクト切り替え時の設定書き換えの手間

---

## システム構成

### 利用するGoogle API

| API | 用途 |
|-----|------|
| Sheets API | 目録・進捗・サマリの管理 |
| Drive API | フォルダ操作、ファイル移動、メタデータ |
| Docs API | ドキュメント作成・編集（実装手順書等の自動生成） |

### 外部サービス

| サービス | 用途 |
|----------|------|
| Memory（ファイル / REST / MCP Memory Server） | セッション状態、identity、現在のプロジェクト |
| RAG Server | 知見検索、目録キャッシュ、プロジェクト設定 |

#### Memory の保存先

`services.memory_server_type` で保存先を 1 つ選ぶ。保存先の間のフォールバックは無い。

| 値 | 保存先 | 注意 |
|----|--------|------|
| `file` | `services.memory_file_path`（絶対パス）の JSON ファイル 1 本 | POSIX 限定（`fcntl` が要る。無い環境では起動時に失敗）。ファイルは自動で作らない。無い・読めない・形が違う・symlink・単独サロゲートを含む・深すぎる入れ子の場合は起動時も読み書きごとにもエラー。パーミッションは所有者だけ（0600 以下）でなければ起動時と書き込み時にエラー（group / other に権限があると、ディレクトリの default ACL が置き換え後のファイルで有効になりうるため）。新しい環境では `{}` を書いたファイルを先に用意する |
| `rest` | `services.memory_server_url` の REST memory サーバ | 既定値。サーバに届かない・`/health` が 2xx でない場合、memory の操作は失敗する（ローカルファイルには落ちない）。404 は「キーが無い」の読み取りも含めて一律エラー（API 契約上の「キー無し」応答を確かめるまで）。書き込みは 2xx でも本文が `"success"` ≠ true や `"error"` を含めば失敗（空の本文は成功扱い） |
| `mcp` | `services.memory_server_url` の MCP/SSE memory サーバ | 接続失敗・tool error・形の違う応答はエラー。「キーが無い」は get tool の明示の `"found": false` だけ。`"found": true` には `value` が必須。set / delete は `{"success": true}` を返したときだけ成功 |

file モードの保証：
- 書き込みは固定のロックファイル `<path>.lock` に `flock` を取り、ディスクから読み直して更新し、同じディレクトリの一時ファイルを fsync → `os.replace` → ディレクトリを fsync してから成功を返す。置換後のディレクトリ同期に失敗した場合は「結果不確定」のエラー（新しい値は既に見えている可能性がある。自動では再試行しない）。
- 一時ファイルは所有者だけの権限で作り、元のファイルの所有者・グループ・パーミッション（所有者だけ）を付けてから書く。付けられなければ書き込みは失敗し、ストアは変わらない。
- 保存ファイルを移動・差し替えるときは、それを開いているプロセスを先に全部止める（書き込み中に消えたファイルは作り直さずエラーにするが、最後の rename との間の競合はコードでは塞げない）。
- 読み取りはロックを取らず毎回ファイルを読む。旧版か新版の、完全な JSON のどちらかを読む。メモリ上のコピーは持たず、`close()` も何も書かない。

保存ファイル同士の照合（移行時など）は `scripts/memory_store_verify.py` で行う。出力は一致したかどうか・件数・ダイジェストだけで、キーや値は出さない。

---

## 設定管理

### 設計方針

- **グローバル設定**: ローカルファイル（環境依存の認証情報等）
- **プロジェクト設定**: RAGに保存（共有可能、ファイル書き換え不要）
- **現在のプロジェクト**: Memory（`services.memory_server_type` の保存先。セッション状態の一部）

### グローバル設定（config.toml）

環境依存の設定のみローカルに保持：

```toml
[google]
credentials_path = "credentials.json"
token_path = "token.json"

[services]
memory_server_type = "file"          # file / rest / mcp（既定 rest）
memory_file_path = "/absolute/path/to/memory.json"   # file のとき（絶対パス）
memory_server_url = "http://localhost:8080"      # rest / mcp のとき
rag_server_url = "http://localhost:8000"

[log]
level = "INFO"           # DEBUG / INFO / WARNING / ERROR
file = ""                # 空 = stdout
format = "text"          # text / json

[session]
auto_save_interval = 20  # メッセージ数
default_user = "default"
```

| 設定項目 | 説明 | デフォルト |
|----------|------|------------|
| `google.credentials_path` | OAuth認証用JSON | `credentials.json` |
| `google.token_path` | トークン保存先 | `token.json` |
| `services.memory_server_type` | Memory の保存先（`file` / `rest` / `mcp`） | `rest` |
| `services.memory_file_path` | file モードの保存ファイル（絶対パス、POSIX のみ） | `""` |
| `services.memory_server_url` | Memory Server URL（rest / mcp） | `http://localhost:8080` |
| `services.rag_server_url` | RAG Server URL | `http://localhost:8000` |
| `log.level` | ログレベル | `INFO` |
| `log.file` | ログファイルパス | `""`（stdout） |
| `log.format` | フォーマット | `text` |
| `session.auto_save_interval` | 自動保存間隔（メッセージ数） | `20` |
| `session.default_user` | デフォルトユーザー | `default` |

### プロジェクト設定（RAG保存）

`setup_project` で設定し、RAGに保存される：

```python
# RAGドキュメント形式
{
    "id": "project:trapxtrap",
    "content": "TrapxTrapCpp - 1v1トラップアクションゲーム",
    "metadata": {
        "type": "project_config",
        "project_id": "trapxtrap",
        "name": "TrapxTrapCpp",
        "description": "1v1トラップアクションゲーム",
        "spreadsheet_id": "1abc...",
        "root_folder_id": "1xyz...",
        "sheets": {
            "summary": "サマリ",
            "progress": "進捗",
            "catalog": "目録"
        },
        "drive": {
            "design_folder": "設計書",
            "procedure_folder": "実装手順書"
        },
        "docs": {
            "template_folder_id": "",
            "default_template": ""
        },
        "options": {
            "auto_sync_catalog": true,
            "auto_create_folders": true
        },
        "created_at": "2025-01-12T...",
        "updated_at": "2025-01-12T..."
    }
}
```

| 設定項目 | 説明 | 必須 |
|----------|------|:----:|
| `project_id` | プロジェクト識別子（英数字） | ✅ |
| `name` | 表示名 | ✅ |
| `description` | 説明 | |
| `spreadsheet_id` | Google SheetsのID | ✅ |
| `root_folder_id` | DriveルートフォルダID | ✅ |
| `sheets.summary` | サマリシート名 | `サマリ` |
| `sheets.progress` | 進捗シート名 | `進捗` |
| `sheets.catalog` | 目録シート名 | `目録` |
| `drive.design_folder` | 設計書フォルダ名 | `設計書` |
| `drive.procedure_folder` | 実装手順書フォルダ名 | `実装手順書` |
| `docs.template_folder_id` | テンプレートフォルダID | |
| `docs.default_template` | デフォルトテンプレート名 | |
| `options.auto_sync_catalog` | 目録自動同期 | `true` |
| `options.auto_create_folders` | フォルダ自動作成 | `true` |

### 現在のプロジェクト（MCP Memory Server）

```python
{
    "key": "prismind:current_project:{user}",
    "value": {
        "project_id": "trapxtrap",
        "switched_at": "2025-01-12T..."
    }
}
```

---

## 情報の分類と保存先

### 保存先ルール

| 情報 | 保存先 | 理由 |
|------|--------|------|
| 設計ドキュメント | Google Docs | バージョン管理、長文、NotebookLM連携 |
| 実装手順書 | Google Docs | 同上 |
| 進捗状態（Phase、タスク） | Google Sheets | 構造化データ、一覧性 |
| 技術知見（解決パターン） | RAG | セマンティック検索 |
| プロジェクト設定 | RAG | 複数プロジェクト対応、共有可能 |
| セッション状態 | MCP Memory Server | 軽量、頻繁更新、開発者・author(ロール)ごとに分割 |
| 目録（マスター） | Google Sheets | 人間も確認できる |
| 目録（キャッシュ） | RAG | 高速検索用 |

### Google Sheets構成（プロジェクトごと）

1つのスプレッドシートに複数シートを配置：

```
[プロジェクト名]_Prismind.gsheet
├── サマリ    # プロジェクト概要、現在の状態
├── 進捗      # フェーズ・タスク一覧
└── 目録      # ドキュメント目録
```

**サマリシートの内容：**
- プロジェクト名
- 現在のフェーズ/タスク
- 最終更新日時
- ブロッカー一覧
- 次のアクション
- 関連リンク

### Google Driveフォルダ構成

```
Google Drive
└── Prismind/
    └── Projects/
        └── [プロジェクト名]/
            ├── 設計書/
            └── 実装手順書/
```

---

## 情報のライフサイクル

### 設計ドキュメント（Google Docs）

| ライフサイクル | タイミング |
|----------------|------------|
| 作成 | プロジェクト開始時、新機能設計時 |
| 更新 | 設計変更時 |
| 参照 | 実装時、仕様確認時 |
| 削除 | 基本的にしない（履歴として残す） |

### 実装手順書（Google Docs）

| ライフサイクル | タイミング |
|----------------|------------|
| 作成 | 新しい実装タスク開始時、複雑な手順を整理したい時 |
| 更新 | 実装実施前の変更のみ |
| 参照 | 実装作業中、過去の実装経緯を確認したい時 |
| 削除 | 基本的にしない |

**補足ルール：**
- 実装実施後に変更が必要な場合は修正用の新規手順書を作成
- 修正が発生したら新しいタスクとして進捗Sheetsに登録

### 進捗状態（Google Sheets）

| ライフサイクル | タイミング |
|----------------|------------|
| 作成 | プロジェクト開始時 |
| 更新 | タスク完了時、Phase移行時、新タスク追加時 |
| 参照 | セッション開始時、作業計画時 |
| 削除 | 基本的にしない（完了タスクも履歴として残す） |

### 技術知見（RAG）

| ライフサイクル | タイミング |
|----------------|------------|
| 作成 | 問題解決時、新しいパターン発見時 |
| 更新 | 知見に誤りがあった時、より良い方法が見つかった時 |
| 参照 | 類似問題に直面した時、実装方針検討時 |
| 削除 | 誤った知見、古くなって有害な情報のみ |

### セッション状態（MCP Memory Server）

| ライフサイクル | タイミング |
|----------------|------------|
| 作成 | プロジェクトで初回作業開始時 |
| 更新 | セッション終了時（毎回） |
| 参照 | セッション開始時（毎回） |
| 削除 | プロジェクト完了時 |

---

## セッション管理

### セッション開始時の手順

| 順序 | 実行者 | 内容 |
|------|--------|------|
| 1 | ユーザー | `start_session` を実行（プロジェクト指定） |
| 2 | Prismind | RAGからプロジェクト設定を取得 |
| 3 | Prismind | セッション状態をMCP Memory Serverから取得 |
| 4 | Prismind | セッション状態を返す |
| 5 | Claude | セッション状態を読み、作業内容を把握 |
| 6 | Claude | 必要そうな追加情報があれば質問する |

### 保存トリガー

| トリガー | 動作 | 通知 |
|----------|------|------|
| `end_session` 実行時 | セッション状態を保存 | 「セッション状態を保存しました。」 |
| 20メッセージごと（設定可） | セッション状態を上書き保存 | 同上 |
| コンテキスト逼迫検知時 | 警告 + 強制保存 | 「コンテキストが逼迫しています。セッション状態を保存しました。」 |

---

## 知見蓄積の判断フロー

### フロー

```
新しい知見が出た
    ↓
Claudeが保存価値を判断
    ↓
保存価値あり → Claudeが提案
  「この知見はRAGに登録しておくと良さそうですが、どうしますか？」
    ↓
ユーザーが承認 → 登録実行
ユーザーが却下 → 登録しない
```

### 保存先判断基準

| 情報の種類 | 保存先 |
|------------|--------|
| 問題解決パターン、技術Tips | RAG |
| 設計判断、アーキテクチャ | Google Docs（設計ドキュメント） |
| 手順、やり方 | Google Docs（実装手順書） |

---

## 目録管理

### 概要

目録はドキュメントへの高速アクセスを実現するためのインデックス。

- **マスター**: Google Sheets（人間も確認できる）
- **キャッシュ**: RAG（高速検索用）

### ドキュメント取得フロー

```
ユーザー: 「WeaponSystem刷新の実装手順書取得して」
    ↓
Claude: get_document("WeaponSystem刷新の実装手順書") を呼ぶ
    ↓
Prismind内部:
  1. RAGで目録を検索（高速）
  2. 該当ドキュメントのID・保存先を特定
  3. Google Docs APIで取得
  4. 内容を返す
```

### 同期機能

| 機能 | 説明 |
|------|------|
| ドキュメント作成時 | Sheets + RAG 両方に登録 |
| `sync_catalog` | Sheetsから RAGに全件再読み込み（リカバリ用） |

### 目録スキーマ

**基本情報：**

| 項目 | 必須 | 説明 |
|------|------|------|
| ドキュメント名 | ✅ | 識別名 |
| 保存先 | ✅ | Google Docs / RAG |
| ID | ✅ | 取得用識別子 |
| 種別 | ✅ | 設計書 / 実装手順書 / 仕様書 / 規約 / 設定 / その他 |

**プロジェクト情報：**

| 項目 | 必須 | 説明 |
|------|------|------|
| プロジェクト | ✅ | 所属プロジェクト |
| フェーズタスク | ✅ | P4-T01 / 共通 / 事前設計 / 技術選定 / 環境構築 / 運用 等 |
| フィーチャー | | 機能名 |

**利用コンテキスト：**

| 項目 | 必須 | 説明 |
|------|------|------|
| 参照タイミング | | 設計時 / 実装時 / レビュー時 / セッション開始時 / トラブル時 / 随時 |
| 関連ドキュメント | | 併せて読むと良い資料のID |

**検索用：**

| 項目 | 必須 | 説明 |
|------|------|------|
| キーワード | ✅ | 検索用タグ |

**運用情報：**

| 項目 | 必須 | 説明 |
|------|------|------|
| 更新日 | ✅ | 最終更新日 |
| 作成者 | | 誰が作ったか |
| ステータス | ✅ | active / archived |

---

## 命名ルール

### 実装手順書

**ファイル名：**

```
P[Phase]_T[Task]_[フィーチャー]_[対象アセット種別]_[連番]

例：
P4_T01_BTノード生成_Blueprint_001
P4_T02_BTノード生成_Blueprint_001（T01の修正 → 新タスク）
P3_T05_WeaponSystem_C++_001
P3_T06_TrapUI_Widget_001
```

**対象アセット種別の例：**
- Blueprint
- C++
- Widget
- Material
- DataAsset
- etc...

**運用ルール：**
- 修正が発生したら新しいタスクとして進捗Sheetsに登録
- タスク番号が変わるので、命名で自然に区別できる

---

## AGENTS.md / CLAUDE.md の方針

Prismindに情報を寄せた結果、ローカルファイルは最小限に：

```
AGENTS.md / CLAUDE.md（超軽量化）
├── プロジェクト名
├── Prismindの使い方（start_session）
└── 「詳細はPrismindから取得せよ」
```

---

## 環境間同期

| 情報 | 同期状態 |
|------|----------|
| Google Drive系 | ✅ 自動同期 |
| RAG | ✅ 共有サーバで解決 |
| MCP Memory Server | ✅ 共有サーバで解決 |
| ローカルファイル（config.toml等） | ⚠️ 最小限に抑えることで影響を軽減 |

---

## ツール設計

### ツール一覧

| カテゴリ | ツール | 概要 |
|----------|--------|------|
| **プロジェクト管理** | `setup_project` | 新規プロジェクトセットアップ |
| | `switch_project` | プロジェクト切り替え |
| | `list_projects` | プロジェクト一覧取得 |
| | `update_project` | プロジェクト設定更新 |
| | `delete_project` | プロジェクト削除（設定のみ） |
| **セッション管理** | `start_session` | セッション開始、状態読み込み |
| | `end_session` | セッション終了、状態保存 |
| | `save_session` | 手動での状態保存 |
| **ドキュメント操作** | `get_document` | 目録から検索してドキュメント取得 |
| | `create_document` | 新規ドキュメント作成 + 目録登録 |
| | `update_document` | ドキュメント更新 + 目録更新 |
| | `update_wiki_page` | Magickit producer 専用：本文と `sources` の冪等キー付きの原子的な条件付き更新 |
| **目録管理** | `search_catalog` | 目録検索 |
| | `sync_catalog` | Sheets→RAG同期 |
| **進捗管理** | `get_progress` | 進捗状態取得 |
| | `update_progress` | タスク完了、Phase移行等 |
| **知見管理** | `add_knowledge` | RAGに知見追加 |
| | `search_knowledge` | RAGから知見検索 |

---

### プロジェクト管理

#### setup_project

新規プロジェクトをセットアップする。

**インターフェース：**

```python
def setup_project(
    project: str,                       # 必須: プロジェクト識別子（英数字）
    name: str,                          # 必須: 表示名
    spreadsheet_id: str,                # 必須: Google SheetsのID
    root_folder_id: str,                # 必須: Google DriveのルートフォルダID
    description: str = "",              # 任意: 説明
    create_sheets: bool = True,         # 任意: シート自動作成
    create_folders: bool = True,        # 任意: フォルダ自動作成
    force: bool = False,                # 任意: 確認をスキップして強制作成
    similarity_threshold: float = 0.7,  # 任意: 類似度閾値（0.0-1.0）
) -> SetupProjectResult
```

**出力：**

```python
@dataclass
class SimilarProject:
    project_id: str
    name: str
    description: str
    similarity: float               # 0.0 - 1.0

@dataclass
class SetupProjectResult:
    success: bool
    project_id: str = ""
    name: str = ""
    sheets_created: list[str]       # 作成されたシート名
    folders_created: list[str]      # 作成されたフォルダ名
    message: str = ""
    
    # 重複/類似チェック結果
    requires_confirmation: bool = False    # 確認が必要か
    duplicate_id: bool = False             # ID重複（エラー）
    duplicate_name: str = ""               # 名前重複したプロジェクトID（警告）
    similar_projects: list[SimilarProject] = []  # 類似プロジェクト一覧
```

**内部処理フロー：**

1. **ID重複チェック**: RAGで `type=project_config & project_id={project}` を検索
   - 存在する場合 → `duplicate_id=True`, `success=False` でエラー終了
2. **名前重複チェック**: RAGで `type=project_config & name={name}` を検索
   - 存在する場合 → `duplicate_name` に該当プロジェクトIDをセット
3. **類似プロジェクト検索**: `name + description` でセマンティック検索
   - 類似度が `similarity_threshold` 以上 → `similar_projects` に追加
4. **確認要否の判定**:
   - `force=False` かつ (名前重複 or 類似プロジェクトあり) → `requires_confirmation=True` で一旦終了
   - `force=True` または 重複・類似なし → 作成処理へ
5. プロジェクト設定をRAGに保存
6. `create_sheets=True` の場合、Sheetsにサマリ/進捗/目録シートを作成
7. `create_folders=True` の場合、Driveに設計書/実装手順書フォルダを作成
8. Memoryに現在プロジェクトとして記録
9. 結果を返す

**使用例：**

```
# ケース1: 完全新規 → そのまま作成
ユーザー: 「NewGameをセットアップして」
Prismind: ID重複なし、類似なし → 作成成功

# ケース2: ID重複 → エラー
ユーザー: 「trapxtrapをセットアップして」
Prismind: 
  duplicate_id=True, success=False
  message="プロジェクト 'trapxtrap' は既に存在します。
           update_project で設定を更新するか、別のIDで作成してください。"

# ケース3: 類似プロジェクトあり → 確認
ユーザー: 「TrapGameをセットアップして。トラップ対戦ゲーム」
Prismind:
  requires_confirmation=True
  similar_projects=[SimilarProject("trapxtrap", "TrapxTrapCpp", "1v1トラップ...", 0.78)]
  message="類似のプロジェクトが見つかりました:
           - trapxtrap (類似度: 78%): TrapxTrapCpp
           新規プロジェクトとして作成しますか？"

Claude: ユーザーに確認

ユーザー: 「新規で作成して」

Claude: setup_project(..., force=True)  # 強制作成
```

---

#### switch_project

プロジェクトを切り替える。

**インターフェース：**

```python
def switch_project(
    project: str,                   # 必須: プロジェクト識別子
) -> SwitchProjectResult
```

**出力：**

```python
@dataclass
class SwitchProjectResult:
    success: bool
    project_id: str
    name: str
    message: str
```

**内部処理フロー：**

1. RAGからプロジェクト設定を取得
2. 存在しない場合はエラー
3. Memoryの現在プロジェクトを更新
4. 結果を返す

---

#### list_projects

登録されているプロジェクト一覧を取得する。

**インターフェース：**

```python
def list_projects() -> ListProjectsResult
```

**出力：**

```python
@dataclass
class ProjectSummary:
    project_id: str
    name: str
    description: str
    updated_at: datetime

@dataclass
class ListProjectsResult:
    success: bool
    projects: list[ProjectSummary]
    current_project: str            # 現在アクティブなプロジェクト
    message: str
```

**内部処理フロー：**

1. RAGから `type=project_config` のドキュメントを全件取得
2. Memoryから現在のプロジェクトを取得
3. 結果を返す

---

#### update_project

プロジェクト設定を更新する。

**インターフェース：**

```python
def update_project(
    project: str,                   # 必須: プロジェクト識別子
    name: str = None,               # 任意: 表示名
    description: str = None,        # 任意: 説明
    spreadsheet_id: str = None,     # 任意: SheetsのID
    root_folder_id: str = None,     # 任意: DriveフォルダID
    **options                       # 任意: その他のオプション
) -> UpdateProjectResult
```

**出力：**

```python
@dataclass
class UpdateProjectResult:
    success: bool
    project_id: str
    updated_fields: list[str]
    message: str
```

---

#### delete_project

プロジェクト設定を削除する（実データは残す）。

**インターフェース：**

```python
def delete_project(
    project: str,                   # 必須: プロジェクト識別子
    confirm: bool = False,          # 必須: 削除確認
) -> DeleteProjectResult
```

**出力：**

```python
@dataclass
class DeleteProjectResult:
    success: bool
    project_id: str
    message: str
```

---

### セッション管理

#### start_session

セッションを開始し、保存された状態を読み込む。

**インターフェース：**

```python
def start_session(
    project: str = None,            # 任意: プロジェクト名（未指定で現在のプロジェクト）
    user: str = None                # 任意: ユーザー識別（デフォルトは設定から）
) -> SessionContext
```

**出力：**

```python
@dataclass
class SessionContext:
    # 基本情報
    project: str
    project_name: str               # 表示名
    user: str
    started_at: datetime
    
    # 進捗状態（MCP Memory Serverから）
    current_phase: str              # 例: "Phase 4"
    current_task: str               # 例: "T01: BTノード生成"
    last_completed: str             # 例: "P3-T12: WeaponSystem統合"
    blockers: list[str]             # 例: ["UE5.7のFGraphNodeCreator問題"]
    
    # 推奨ドキュメント
    recommended_docs: list[DocReference]
    
    # メモ（前回セッション終了時のメモ）
    notes: str

@dataclass
class DocReference:
    name: str           # ドキュメント名
    doc_id: str         # 取得用ID
    reason: str         # 推奨理由（例: "現在タスクの実装手順書"）
```

**内部処理フロー：**

1. project未指定の場合、Memoryから現在のプロジェクトを取得
2. RAGからプロジェクト設定を取得
3. MCP Memory Serverからセッション状態取得（キー: `session:{project}:{user}`）
4. Google Sheetsから進捗状態取得（最新確認）
5. 状態の整合性チェック（差異があればSheetsを正とする）
6. 推奨ドキュメントを特定（目録から current_phase + current_task でフィルタ）
7. SessionContextを返す

---

#### end_session

セッションを終了し、状態を保存する。

**インターフェース：**

```python
def end_session(
    summary: str = None,            # 任意: 今回の作業サマリ
    next_action: str = None,        # 任意: 次回やるべきこと
    blockers: list[str] = None,     # 任意: ブロッカー更新
    notes: str = None               # 任意: 引き継ぎメモ
) -> EndSessionResult
```

**出力：**

```python
@dataclass
class EndSessionResult:
    success: bool
    session_duration: timedelta
    saved_to: list[str]             # 例: ["MCP Memory Server", "Google Sheets"]
    message: str                    # 例: "セッション状態を保存しました"
```

**内部処理フロー：**

1. 現在のセッション状態を収集
2. MCP Memory Serverに保存（キー: `session:{project}:{user}`）
3. Google Sheetsの進捗を更新（必要に応じて）
4. EndSessionResultを返す

**保存されるセッション状態：**

```python
@dataclass
class SessionState:
    project: str
    user: str
    current_phase: str
    current_task: str
    last_completed: str
    blockers: list[str]
    notes: str
    last_summary: str           # 直近の作業サマリ
    next_action: str            # 次回やるべきこと
    updated_at: datetime
```

---

#### save_session

セッションを終了せずに状態を保存する。

**インターフェース：**

```python
def save_session(
    summary: str = None,
    next_action: str = None,
    blockers: list[str] = None,
    notes: str = None
) -> SaveSessionResult
```

**出力：**

```python
@dataclass
class SaveSessionResult:
    success: bool
    saved_to: list[str]
    message: str                    # 例: "セッション状態を保存しました"
```

**end_session との違い：**

| 項目 | save_session | end_session |
|------|--------------|-------------|
| セッション継続 | する | しない |
| 用途 | 途中保存、自動保存 | 明示的な終了 |
| session_duration | 返さない | 返す |

---

### ドキュメント操作

#### get_document

目録から検索してドキュメントを取得する。

**インターフェース：**

```python
def get_document(
    query: str = None,              # 任意: 検索クエリ
    doc_id: str = None,             # 任意: 直接ID指定
    doc_type: str = None,           # 任意: 種別フィルタ
    phase_task: str = None          # 任意: フェーズタスクフィルタ（例: "P4-T01"）
) -> DocumentResult
```

**出力：**

```python
@dataclass
class DocumentResult:
    found: bool
    document: Document              # 見つかった場合
    candidates: list[DocReference]  # 複数候補がある場合
    message: str

@dataclass
class Document:
    doc_id: str
    name: str
    doc_type: str                   # 設計書/実装手順書/等
    content: str                    # ドキュメント本文
    source: str                     # Google Docs / RAG
    metadata: dict                  # 更新日、作成者等
```

**内部処理フロー：**

1. doc_id指定あり → Google Docs APIで直接取得
2. query指定あり → 目録(RAG)を検索
3. 候補が1件 → 取得して返す
4. 候補が複数 → candidatesとして返す（ユーザーに選択させる）
5. 候補なし → found=False

---

#### create_document

新規ドキュメントを作成し、目録に登録する。

**インターフェース：**

```python
def create_document(
    name: str,                      # 必須: ドキュメント名
    doc_type: str,                  # 必須: 種別
    content: str,                   # 必須: 本文
    phase_task: str,                # 必須: フェーズタスク
    feature: str = None,            # 任意: フィーチャー
    keywords: list[str] = None,     # 任意: 検索キーワード（未指定時は自動生成）
    reference_timing: str = None,   # 任意: 参照タイミング
    related_docs: list[str] = None  # 任意: 関連ドキュメントID
) -> CreateDocumentResult
```

**出力：**

```python
@dataclass
class CreateDocumentResult:
    success: bool
    doc_id: str                     # 生成されたID
    name: str
    doc_url: str                    # Google DocsのURL
    source: str                     # Google Docs
    catalog_registered: bool        # 目録登録成功
    message: str
```

**内部処理フロー：**

1. 現在のプロジェクト設定を取得
2. ドキュメント種別に応じたフォルダを特定（存在しない場合は作成）
3. Drive APIで正しいフォルダにドキュメントを作成
4. Docs APIでコンテンツを追加（見出し + 本文）
5. keywordsが未指定の場合、自動生成（ドキュメント名 + content から抽出）
6. 目録に登録（Google Sheets）
7. 目録キャッシュに登録（RAG）
8. 結果を返す

---

#### update_document

ドキュメントを更新し、目録も更新する。

**インターフェース：**

```python
def update_document(
    doc_id: str,                    # 必須: 更新対象ID
    content: str = None,            # 任意: 本文更新
    append: bool = False,           # 任意: Trueなら追記、Falseなら置換
    metadata: dict = None           # 任意: メタデータ更新
) -> UpdateDocumentResult
```

**出力：**

```python
@dataclass
class UpdateDocumentResult:
    success: bool
    doc_id: str
    updated_fields: list[str]       # 例: ["content", "keywords"]
    message: str
```

**内部処理フロー：**

1. Google Docs APIでドキュメントを更新
2. 目録を更新（Google Sheets）← 更新日を更新
3. 目録キャッシュを更新（RAG）
4. 結果を返す

---

### 目録管理

#### search_catalog

目録を検索する。

**インターフェース：**

```python
def search_catalog(
    query: str = None,              # 任意: フリーテキスト検索
    project: str = None,            # 任意: プロジェクトフィルタ
    doc_type: str = None,           # 任意: 種別フィルタ
    phase_task: str = None,         # 任意: フェーズタスクフィルタ
    feature: str = None,            # 任意: フィーチャーフィルタ
    reference_timing: str = None,   # 任意: 参照タイミングフィルタ
    status: str = "active",         # 任意: ステータス（active/archived/all）
    limit: int = 10                 # 任意: 最大件数
) -> SearchCatalogResult
```

**出力：**

```python
@dataclass
class SearchCatalogResult:
    success: bool
    total_count: int
    documents: list[CatalogEntry]
    message: str

@dataclass
class CatalogEntry:
    doc_id: str
    name: str
    doc_type: str
    project: str
    phase_task: str
    feature: str
    source: str                     # Google Docs / RAG
    updated_at: datetime
    keywords: list[str]
    reference_timing: str
```

**内部処理フロー：**

1. RAG（目録キャッシュ）で検索
2. フィルタ条件適用
3. 結果を整形して返す

---

#### sync_catalog

Google Sheets（目録マスター）からRAG（目録キャッシュ）へ同期する。

**インターフェース：**

```python
def sync_catalog(
    project: str = None             # 任意: 特定プロジェクトのみ同期（未指定で現在のプロジェクト）
) -> SyncCatalogResult
```

**出力：**

```python
@dataclass
class SyncCatalogResult:
    success: bool
    synced_count: int               # 同期した件数
    message: str
```

**内部処理フロー：**

1. Google Sheets（目録マスター）から全件取得
2. RAGの該当範囲をクリア
3. RAGに登録
4. 結果を返す

**用途：**
- 定期的な整合性維持
- 手動でSheetsを編集した後の反映
- 障害復旧時のキャッシュ再構築

---

### 進捗管理

#### get_progress

プロジェクトの進捗状態を取得する。

**インターフェース：**

```python
def get_progress(
    project: str = None,            # 任意: プロジェクト名（未指定で現在のプロジェクト）
    phase: str = None,              # 任意: 特定フェーズのみ
    include_completed: bool = False # 任意: 完了タスクも含める
) -> GetProgressResult
```

**出力：**

```python
@dataclass
class GetProgressResult:
    success: bool
    project: str
    current_phase: str
    phases: list[PhaseProgress]
    message: str
    root_folder_id: str = ""        # プロジェクト固有ID（Magickit が UTID 生成に使う）

@dataclass
class PhaseProgress:
    phase: str                      # 例: "Phase 4"
    status: str                     # not_started / in_progress / completed
    tasks: list[TaskProgress]

@dataclass
class TaskProgress:
    task_id: str                    # 例: "T01"
    name: str                       # 例: "BTノード生成"
    status: str                     # not_started / in_progress / completed / blocked
    blockers: list[str]             # ブロッカーがあれば
    completed_at: datetime          # 完了日時（完了時のみ）
    notes: str                      # 備考
    # v2 拡張フィールド
    priority: str = "medium"        # high / medium / low
    category: str = ""              # bug / feature / refactor / design / test 等
    blocked_by: list[str] = []      # 依存タスクID（例: ["T01", "T02"]）
```

**スプレッドシートカラム構成：**

| カラム | 項目 | 備考 |
|--------|------|------|
| A | フェーズ | Phase 4 等 |
| B | タスクID | T01 等 |
| C | タスク名 | |
| D | ステータス | not_started/in_progress/completed/blocked |
| E | ブロッカー | カンマ区切り |
| F | 完了日 | ISO形式 |
| G | 備考 | |
| H | 優先度 | high/medium/low（v2） |
| I | カテゴリ | bug/feature/refactor/design/test（v2） |
| J | 依存タスク | カンマ区切りのタスクID（v2） |

※ H〜J列は後方互換性あり。古いシートでも動作。

**内部処理フロー：**

1. 現在のプロジェクト設定を取得
2. Google Sheets（進捗シート）から取得
3. フィルタ適用
4. 結果を返す

---

#### update_progress

タスクのステータスを更新または新規タスクを追加する。

**インターフェース：**

```python
def update_progress(
    task_id: str,                   # 必須: タスクID（例: "P4-T01"）
    status: str = None,             # 任意: ステータス変更
    blockers: list[str] = None,     # 任意: ブロッカー更新
    notes: str = None,              # 任意: 備考更新
    priority: str = None,           # 任意: 優先度（high/medium/low）（v2）
    category: str = None,           # 任意: カテゴリ（v2）
    blocked_by: list[str] = None,   # 任意: 依存タスクID（v2）
    new_task: TaskDefinition = None # 任意: 新規タスク追加
) -> UpdateProgressResult

@dataclass
class TaskDefinition:
    phase: str                      # 例: "Phase 4"
    task_id: str                    # 例: "T02"
    name: str                       # 例: "BTノード接続"
    description: str = None
    priority: str = "medium"        # 優先度（v2）
    category: str = ""              # カテゴリ（v2）
    blocked_by: list[str] = []      # 依存タスクID（v2）
```

**出力：**

```python
@dataclass
class UpdateProgressResult:
    success: bool
    project: str
    task_id: str
    updated_fields: list[str]
    message: str
```

**内部処理フロー：**

1. new_task 指定あり → 新規タスク追加
2. それ以外 → 既存タスク更新
3. Google Sheets（進捗シート）を更新
4. セッション状態も更新（MCP Memory Server）
5. 結果を返す

---

### 知見管理

#### add_knowledge

RAGに知見を追加する。

**インターフェース：**

```python
def add_knowledge(
    content: str,                   # 必須: 知見の内容
    category: str,                  # 必須: カテゴリ（問題解決/技術Tips/ベストプラクティス/落とし穴/等）
    project: str = None,            # 任意: 関連プロジェクト（汎用知見なら未指定）
    tags: list[str] = None,         # 任意: タグ（未指定時は自動生成）
    source: str = None              # 任意: 情報源（どこで得た知見か）
) -> AddKnowledgeResult
```

**出力：**

```python
@dataclass
class AddKnowledgeResult:
    success: bool
    knowledge_id: str               # 生成されたID
    tags: list[str]                 # 最終的なタグ（自動生成含む）
    message: str
```

**内部処理フロー：**

1. tags が未指定の場合、自動生成（content から重要語抽出）
2. RAGに登録（メタデータ: category, project, tags, source, created_at）
3. 結果を返す

---

#### search_knowledge

RAGから知見を検索する。

**インターフェース：**

```python
def search_knowledge(
    query: str,                     # 必須: 検索クエリ
    category: str = None,           # 任意: カテゴリフィルタ
    project: str = None,            # 任意: プロジェクトフィルタ（未指定で汎用含む全件）
    tags: list[str] = None,         # 任意: タグフィルタ（AND条件）
    limit: int = 5                  # 任意: 最大件数
) -> SearchKnowledgeResult
```

**出力：**

```python
@dataclass
class SearchKnowledgeResult:
    success: bool
    total_count: int
    knowledge: list[KnowledgeEntry]
    message: str

@dataclass
class KnowledgeEntry:
    knowledge_id: str
    content: str
    category: str
    project: str                    # None なら汎用知見
    tags: list[str]
    source: str
    created_at: datetime
    relevance_score: float          # 検索スコア
```

**内部処理フロー：**

1. RAGでセマンティック検索
2. フィルタ条件適用
3. スコア順にソート
4. 結果を返す

---

## 条件付き書き込み（filesystem store, R3）

出どころは spirrow-prismind/T-prismind-conditional-write-and-sources-index（設計は msg-216・msg-218・msg-220・msg-222・msg-224）です。実装は `integrations/filesystem_document_store.py` と `integrations/doc_lock.py` にあります。

- **revision**：`"sha256:" + hex(sha256(ファイルの生バイト列))` です。frontmatter と本文の両方を含みます。`get_document` / `read` / `scan` は、ファイルを 1 回だけ読んだバイト列から本文・frontmatter・revision を作ります。Google store の revision は常に `None` で、`expected_revision` と `frontmatter` の指定は何も書かずに断ります（`ConditionalWriteUnsupported`）。
- **排他区間**：プロセス内で path ごとに持つ Lock と OS のファイルロック（POSIX は `fcntl.flock`、Windows は `msvcrt.locking`）を重ねて取ります。ロックファイルは `$SPIRROW_PRISMIND_LOCK_DIR`（絶対パス）に置き、未設定なら `<tempdir>/spirrow-prismind-locks/` に置きます。プロセス間の排他が成り立つのは、同じロックディレクトリを同じファイルシステム上で解決し、文書を同じパスで見ているプロセスの間だけです。`TMPDIR` が違う、または systemd の `PrivateTmp=` で `/tmp` が分かれていると、別のロックファイルを取ってしまいます。そのため、同じ docs ツリーに書くプロセス（MCP サーバ、sync ジョブ）は、`<tempdir>` を共有していると分かっている場合を除き、すべて同じ `SPIRROW_PRISMIND_LOCK_DIR` を設定してください。POSIX では、このディレクトリはサービスの uid だけのものでなければなりません（0o700 で作る。既にあるものは、symlink でない・所有者が実効 uid であることを確かめ、広ければ 0o700 に狭める。満たさなければ `LockDirUnsafe` で書き込みを断る）。ロックファイルは symlink をたどらずに開き、実効 uid の通常ファイルであることを確かめます。同じ docs ツリーに書くプロセスは、すべて同じユーザーで動かしてください。canonical の文書を編集するときのキーは、書き込み先の working 側のパスです。
- **更新**：lock を取る → 対象を 1 回だけ読む → 比べる → 同じディレクトリの tmp に書いて fsync する → 対象を読み直して比べる → `os.replace` する。失敗の検査はすべて `os.replace` より前に行います。lock を取った後に対象が無くなっていれば、作り直さずに `DocumentNotFound` で失敗させます。lock の中で読んだバイト列から id を求め（索引と同じ規則）、頼まれた id と違えば、同じ名前に別の文書が来ているので `DocumentNotFound` で失敗させます（更新・アーカイブ・完全削除・移動のすべて）。書き込み権限の無いファイル（`0o444` など）は置き換えずに `PermissionError` で断ります。`os.replace` の直前にも、対象がまだ書き込めること、POSIX では mode・所有者・グループが tmp と同じで ACL が無いことを確かめ、tmp を用意した後に変わっていれば `PermissionError` で断ります（置き換えで元の設定に戻してしまわないため）。アーカイブも同じ手順（読み直しと最後の検査を含む）で置き換えます。置き換えるファイルの所有者とグループは、内容を書く前に tmp へ引き継ぎます。引き継げないとき（別ユーザーのファイル、サービスが属していないグループ）や POSIX ACL があるときは、書かずに `PermissionError` で断ります。tmp の名前は `.<文書名の sha256 の先頭 16 桁>.<16 桁の乱数>.tmp`（文書名によらず 38 バイト）です。1 時間より古い同じ文書の tmp（この形と完全に一致するものだけ）は、その文書の更新かアーカイブが置き換えに成功した後に消します。新規作成と移動は掃除しません。
- **新規作成**：書き切った tmp を上書き禁止の `os.link` で公開します。名前が埋まっていれば `DocumentAlreadyExists` を投げます。同じ相対パスの canonical 文書がある場合も同じです。
- **移動**（段階 2b-2。段階 2b-1 の約束はすべて引き継ぎます）：同じホスト、同じロックディレクトリで `doc_lock` の規約に参加する `write`、`archive`、`move` は、取得対象のロックキーが重なる場合、そのキーを保持する処理区間を相互排他で実行します。`move` は移動元と移動先の両方のロックを、キーの昇順で取り、保持したまま移動元の読み取りと確認、移動先の公開、移動元の削除を実行します。パスのロックの後に、文書 id のロック（`id_lock`）も取り、移動元の削除が終わるまで保持します。1 回目の移動でも、移動済みの作業コピーをさらに動かす 2 回目以降の移動でも同じです（段階 3、#48）。id の解決が正本に行き着いた `write` も、パスのロックの後に同じ id ロックを取ってから索引を引き直すので、移動の途中を見て作業コピーを二重に作ることはありません。ロックは必ずパス、id の順に取り、id ロックを持ったままパスのロックは取りません。パスのロックキーは、親ディレクトリだけを実パスに解決し、名前はそのまま残した形です（`normcase(join(realpath(parent), name))`）。移動元と移動先のキーが同じかどうかの判定も、このキーで行います。キーが重ならない操作は同時に実行され得ます。ロックを取る前の処理も、キーが重なる操作の間で並行し得ます。移動元と移動先のロックキーが同じになる `move` は、ロックを取る前に拒否します。ロックの中で、移動元を 1 つの記述子から読み、そのバイト列が頼まれた id の文書であることを確かめます（違えば、または無くなっていれば `DocumentNotFound`）。frontmatter に `id` が無く移動先で仮の id が変わる文書の `move` は拒否します。ロックの中で確認した時点で移動先に既にあるディレクトリエントリ（リンク先の無いシンボリックリンクを含む。`lstat` で確かめます）への `move` は拒否します。移動先は移動元の `os.link` で、上書き禁止で公開します。確認の後に移動先の名前が埋まっていても、上書きせずに失敗させます。別のファイルシステムやマウントへの移動（`EXDEV`）はコピーせずに拒否し、移動元はそのまま残します。公開した直後に、移動先が読んだのと同じファイル（同じ dev と inode）で、読んだのと同じバイト列であることを確かめます。読んだ後に移動元が差し替えられていた、またはその場で書き換えられていた場合は、移動先は移動元の今のファイルの余分な名前なので、それを消して戻し、失敗させます。消す前に、移動元がまだ移動先と同じファイルであることをもう一度確かめ、無くなっていたり、置き換わっていたり、調べられなかったりすれば、移動先を残して両方のパスを示します。消せなかったときも両方のパスを示すエラーにします。移動元を消す直前に、移動先がまだ自分の公開したファイルで読んだバイト列のままであること、移動元がまだ移したファイル（同じ dev と inode、同じバイト列）であることを確かめます。移動先が置き換わっていれば移動元を残して失敗させ、移動元が置き換わっていれば移動元を残して移動先を消して戻し、移動元が消えていれば移動先を残して失敗させます。移動元を消せなかったとき（割り込みを含む）は、消そうとした後に移動元を調べ直し、移動元がまだ移したファイルで、移動先も自分の公開したファイル（dev と inode が同じ、同じバイト列）である場合だけ移動先を消して戻します。移動元が無くなっていれば（消す操作は効いていた）移動先を残し、移動元が別のファイルになっていたり調べられなかったりすれば、何も消さずに両方のパスを示します。割り込み（`KeyboardInterrupt` など）は、そのまま投げ直します。移動先が別のファイルに置き換わっていれば触らず、両方のパスを示すエラーにします。消そうとして移動元が無かったときも移動先を残し、調べられなかった（不在以外のエラー）ときは何も消さずに両方のパスを示します。約束しないこと：規約に参加していない外部のエディタが、移動元を消す直前の確認から削除（または戻すための移動先の削除）までの間に移動元や移動先を変更・置き換えた場合は検出できません。外部のエディタは `doc_lock` を取らないので、ロックはこの区間を守りません。

保証の範囲（msg-222、保証 1 は msg-224 の文）。保証の文はここだけに置きます。`FilesystemDocumentStore.write` の docstring はここを指すだけです：

1. 条件付き更新：lock の中で比べた時点の revision（最初の読み取りと `os.replace` 直前の読み直しのどちらでも）が `expected_revision` と違えば、`RevisionMismatch` で失敗し、何も書きません。同じ revision をもとにした更新が競合したときは、先の更新で内容のハッシュが変わり、後の更新が比べる時点までその値が保たれていれば、後の更新は失敗します。先の更新が同じバイト列を書き戻した場合や、ほかの書き込みで元のバイト列に戻った場合（ABA）は、ハッシュが同じなので後の更新も成功します。
2. 無条件の更新：`expected_revision` の無い更新は、lock の順番に従って実行され、先の更新を上書きしえます。条件付き更新が先に終わっていた場合も、その後に来た無条件の更新は成功しえます。
3. lock を取らない直接の保存（外部のエディタなど）：比べる対象は保存したという操作ではなく、観測したバイト列です。
   - lock の中の最初の読み取りか、`os.replace` の直前の読み直しで、`expected_revision` と違うバイト列が見えれば conflict になり、何も書きません。
   - 同じバイト列で保存し直した場合と、いったん変えてから元のバイト列に戻した場合は、内容のハッシュでは見分けられないので、conflict にはなりません。
   - 直前の読み直しから `os.replace` までの間に保存された版は、上書きされえます。
4. 新規作成：同じ名前で同時に作ったとき、成功するのは 1 件だけです（上書き禁止の link で公開します）。
5. 読み取りの一貫性：ストアが公開する更新は atomic なので、ストアの書き込みと同時に読んだ結果は、旧版か新版のどちらかです。本文・frontmatter・revision は 1 回だけ読んだバイト列から作ります。外部のエディタがファイルをその場で書き換えている最中の読み取りは、この保証の外です。

MCP の口：`get_document` は `document.revision` を返します。`update_document` は `expected_revision` と `frontmatter` を受け取り、`revision`・`conflict`・`current_revision` を返します。`create_document` は `revision` を返し、名前が衝突したときは `already_exists: true` を返します。条件付きの更新と移動を同時に指定したとき、また `expected_revision` に `content` も `frontmatter` も伴わないときは、`update_document` が何も書かずに断ります。`update_document` の移動（`doc_type` の変更）を store が拒否したとき（移動先と移動元のロックキーが同じ、仮の id が変わる、移動先が埋まっている、マウントをまたぐ、移動の途中で文書が変わった・戻せなかった）は `success=False` を返し、`message` に store のエラーをそのまま含めます。両方のパスを示すエラーでは、復旧に要る移動元と移動先の両方のパスが `message` に残ります。割り込み（`KeyboardInterrupt` など）は変換せずにそのまま投げ直します。本文や frontmatter の書き込みが済んだあとで失敗したとき（移動の拒否、未登録の `doc_type`、目録更新の例外）は、書き込みを取り消しません。`success=False` に書き込み後の `revision` と `updated_fields` を付け、`message` で書き込みが反映済みであることを伝えます。

## update_wiki_page（冪等キー付きの原子的な条件付き更新、PR-B で公開）

設計：thread T-prismind-idempotent-atomic-update。依頼は msg-867（P3 の文面）、設計は msg-869 を msg-871・msg-873・msg-875・msg-877 で改訂したもので、Einstein の go は msg-878 です。PR-A は内部の実装だけで、どの transport にも出していませんでした。PR-B（設計 msg-1103、go msg-1104・msg-1125）で、`update_document` と同じ transport（legacy の app と principal の app の両方）に登録しました（`tests/test_wiki_update.py::TestPublished`）。PR-A が挙げた公開の前提のうち「producer を呼び手が操作できない情報で区別できること」（msg-871 R8）は、裁定 msg-1099（Takahito 承認 2026-12-25、なりすまし対策はしない）で取り下げられました。もう 1 つの前提（下の「適用時 revision を返せない場合」を P3 が受け入れること）は満たされています：P3 は msg-1031（P3 側の確定版は spirrow-magickit/T-llm-wiki-ingest-and-query msg-3425）で、`applied_revision: null` と `applied_revision_status: "unknown_after_unmanaged_edit"` の付いた `already_applied` を受け入れ、自分の側で `needs_human` として扱うと回答しました。msg-1034 で PR-B の条件 (b) が満たされたと記録されています。

producer の判定（判定 1）：必須の引数 `producer` が、`call_auth.PRODUCER_ID`（`"magickit-wiki-ingest"`）と型まで含めて完全に一致するときだけ producer と認めます。別の名前、大文字・小文字の違い、前後の空白、空白だけの文字列、空文字、キーが無いもの、文字列でないものは、すべて `unauthorized` です（`tests/test_wiki_update.py::TestUnauthorized`）。これは `author` と同じ自己申告で、呼び手の本人性は保証しません。目的は、Magickit producer として名乗った呼び出しだけを通し、ほかの名前での利用を断ることです。出どころは msg-1099（なりすまし対策はしない）と msg-867（Magickit producer に限る）です。`producer` は他の引数と同じく指紋に含めます。契約に無い引数（`doc_id`・`expected_revision`・`idempotency_key`・`content`・`sources_upsert`・`expect_no_prior_producer_write`・`producer` 以外）は、判定 1 のあとに判定 2 の入力エラー（`invalid_input`）として断ります。捨てて進めると指紋から漏れ、その引数だけが違う再送が `already_applied` になるためです（`tests/test_wiki_update.py::TestPublished::test_unknown_argument_is_input_error`）。transport のスキーマでは、どの引数にも型を付けず、必須にもしません。そのため `producer` の欠落や、ほかの引数の型違い、`content: null` も、スキーマ検証で弾かれずにハンドラーまで届き、判定 1・2 の順序が transport の入口でも守られます（`tests/test_wiki_update.py::TestPublished::test_refused_through_mcp_changes_nothing`）。

判定の順序（固定）：1 認可 → 2 入力検証 → 3 同じ `doc_id` と `idempotency_key` の記録の照合（指紋が同じなら `already_applied`、違えば `idempotency_conflict`）→ 4 `expect_no_prior_producer_write` が `true` のときだけ（この発動条件は PR #68 のもので、R3-a でも変えません。`false` を明示した要求と、キーを送らない要求は 4 を飛ばします）、上から順に確かめます：記録が 1 件以上あれば `prior_producer_write_exists`、記録が無く frontmatter に空でない `sources` があれば `prior_sources_exist`（R3-a）→ 5 `expected_revision` が合わなければ `revision_mismatch` → 6 適用して `applied`。`sources` は、キーが無い・`null`・空の list のとき空、要素が 1 つ以上の list のとき空でない、`null` 以外で list でない値（空文字列、空の mapping、`false`、`0` を含みます）は判断できない値として空でない側に倒します（真偽値ではなく型と要素の数で判定します）。`prior_producer_write_exists`・`prior_sources_exist`・`revision_mismatch` は、3 で「このキーはまだ適用されていない」と確かめたあとにしか返らず、どれも何も変更せず冪等記録も残しません。再送も毎回 1 の認可と 2 の入力検証から始まります。失敗した書き込み（`SealRenderInvariantError` を含む）は冪等記録を残さないので、3 はその失敗を適用済みとして扱いません。判定 1 で `unauthorized` になった呼び出しでは、入力検証も store の呼び出しも起きず、適用済みのキーを別の producer 名で送り直しても、記録があることは応答に出ません（`tests/test_wiki_update.py::TestUnauthorized::test_applied_key_under_another_name_reveals_nothing`）。

- 指紋：`idempotency_key` を除く引数全体を正規化した JSON（`sort_keys`、区切り文字固定、UTF-8）の sha256。送られなかったキーは指紋に含めません。`expected_revision` と `producer` も含みます。
- `content` を送らなければ本文は変わりません。`content: null` は入力エラーです。
- `sources_upsert` は `key` が同じ要素を置き換え、無ければ末尾に足します。要素は `sources` の索引と同じ規則で検証します。
- `ingested` は `sources` の要素ごとの項目で、Prismind だけが付けます（依頼は msg-1031 §2、設計は msg-1034 を msg-1036 で改訂したもの、go は msg-1037。PR-A3）。値は UTC の日付（`YYYY-MM-DD`、年は常に 4 桁に 0 埋め）です。時計を注入しない場合（`now=None`）、時刻は判定 6 で文書のロックを取ったあとに読みます（ロック待ちで日付をまたいでも、要素を足した日の日付になります）。時計を注入する場合（`now`）、ファイルを読む前に検査し、timezone 付きの `datetime` は UTC に変換してから日付を取り、timezone の無い `datetime`、それ以外の値、UTC に変換すると範囲外になる値は `ValueError` で断ります（`wiki_update.utc_clock` / `wiki_update.ingested_date`、`tests/test_wiki_update.py::TestIngestedDate`）。`sources_upsert` の要素に `ingested` キーがあれば（`null` を含む）判定 2 の入力エラーで、何も変更しません。

  | 場合 | その要素の `ingested` |
  |---|---|
  | `sources_upsert` で新しく足した要素（`content` の有無は問わない） | その日の日付を付ける |
  | `content` を伴う更新で、`sources_upsert` に含まれていた既存の要素 | その日の日付にする |
  | `content` の無い更新で、`sources_upsert` に含まれていた既存の要素 | 変えない（もともと無ければ無いまま） |
  | `sources_upsert` に含まれていない要素 | 変えない |

  frontmatter の最上位の `ingested` は `update_wiki_page` が書かなくなりました。すでに値がある文書ではそのまま残します（移行処理はしません）。最上位の `ingested` は、下の内部の項目として通常の保存経路から守る扱いのままです。`ingested` は要求に含まれないので指紋は変わらず、`already_applied` の再送では何も書かないので日付も変わりません（`tests/test_wiki_update.py::TestPerItemIngested`）。
- filesystem store だけが実装します。Google store は `ConditionalWriteUnsupported` で断ります。

revision の定義は変えません（ファイル全体のバイト列の sha256）。冪等記録は frontmatter の `prismind_idempotency` に `{<key>: {fp, applied_revision}}` の形で置き、判定と本文・`sources`・`ingested`・記録を、既存の lock の中の 1 回の読み取りと 1 回の `os.replace` で確定します。初版では記録を消しません。

最新の適用の記録（`applied_revision: current`、文書ごとに多くても 1 件）だけが `seal_pad`（書き込みごとの乱数。秘密ではありません）と `seal` を持ちます。`seal` の行の字句形式は `^[ ]+seal: "sha256:<64 桁の小文字 hex>"$` に固定で、`seal` はファイルの文字列のうちその行の hex を `seal_pad` の hex に置き換えたものの sha256 です。

- 管理下の保存（通常の更新、frontmatter の書き込み、archive、`update_wiki_page`）は、lock の中で最初に読んだバイト列で `current` を検証し、封印が一致すればそのバイト列の revision、一致しなければ `unknown` に具体化して、`seal` と `seal_pad` を消します。具体化はその保存と同じ `os.replace` に入ります。
- `current` を持つ文書への無条件の書き込みは、最初に読んだバイト列と `os.replace` 直前の読み直しで観測したバイト列が違えば `ConcurrentExternalEdit` で失敗し、何も書きません。読み直した時点で元のバイト列に戻っている変更（A→B→A）と、読み直しのあとの変更は対象外です（保証 3 と同じ限定）。読み直しのあとの変更が上書きされた場合、具体化した値は最初に読んだバイト列のもので、置き換えられた直前の版とは対応しません。
- 封印の行が 1 行でないとき（0 行は renderer の出力形式の違反、2 行以上は乱数の偶然の重複）は、引き直さずに `SealRenderInvariantError` で失敗し、一時ファイルも作らず何も書きません。

適用時 revision を返せない場合：そのキーが `current` の状態で、再送時または次の管理下の保存時に、管理外編集による封印の不一致を検出した場合です。後者では `unknown` が保存され、その後の再送でも同じ応答になります。応答は `already_applied` に `applied_revision: null` と `applied_revision_status: "unknown_after_unmanaged_edit"` を付けたものです。封印が一致する状態で管理下の保存が行われ、適用時 revision が具体値として保存された場合、その後の管理外編集によってその値が失われることはありません。管理外の編集で冪等記録そのもの（`seal` と `seal_pad` の行の書き方を含む）が変えられた・消された・計算し直された場合は保証しません。

Prismind だけが書く frontmatter のキーは `sources`・`ingested`・`prismind_idempotency` です。通常の保存経路（`create`、`write`、archive）では：

- キーを送らなければ、今の値をそのまま残します。
- キーを送り、今の値と型まで含めて同じなら受け付け、保存するのは lock の中で読んだ今の値です（`True` と `1`、`1` と `1.0` は別物です。キーが無いことと `null` も区別します）。
- それ以外（今の値が無い場合、新規作成の場合を含む）は `InternalFieldProtected` で断り、何も書きません。frontmatter の無い文書で、本文の先頭の frontmatter 形のブロックからこれらのキーを入れることも断ります。

---

## 今後のTODO

- [x] Prismindのツール設計
- [x] 設定管理方式の設計
- [x] プロジェクト管理ツールの設計
- [ ] Google API連携実装（Sheets + Drive + Docs）
- [ ] RAG連携実装
- [ ] MCP Memory Server連携実装
- [ ] プロジェクト管理機能実装
- [ ] セッション管理機能実装
- [ ] ドキュメント操作機能実装
- [ ] 目録管理機能実装
- [ ] 進捗管理機能実装
- [ ] 知見管理機能実装
- [ ] 自動保存機能実装
- [ ] コンテキスト逼迫検知機能

---

## 更新履歴

| 日付 | 内容 |
|------|------|
| 2025-02-04 | DocumentTypeモデルにfolder_idsフィールド追加。フォルダIDキャッシュにより同名フォルダ重複作成バグを修正 |
| 2025-01-29 | TaskProgressにv2拡張フィールド追加（priority, category, blocked_by）|
| 2025-01-28 | create_documentの内部処理フローを「作成→移動」から「最初から正しいフォルダに作成」に変更 |
| 2025-01-12 | setup_projectに重複チェック・類似プロジェクト検索機能追加 |
| 2025-01-12 | プロジェクト管理ツール追加、設定管理方式変更、Google Docs API追加 |
| 2025-01-12 | ツール設計追加（11ツール） |
| 2025-01-12 | 初版作成 |
