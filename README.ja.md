# Spirrow-Prismind

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)
[![Python 3.11+](https://img.shields.io/badge/python-3.11+-blue.svg)](https://www.python.org/downloads/)
[![MCP](https://img.shields.io/badge/MCP-Compatible-green.svg)](https://modelcontextprotocol.io)

**コンテキスト対応のナレッジ管理MCPサーバー**

複数の情報源（Google Drive、RAG、MCP Memory Server）を統合し、AIアシスタント向けにコンテキスト対応のナレッジ管理を提供するMCP（Model Context Protocol）サーバーです。

> **Note**: English version is available in [README.md](README.md)

## 特徴

- **セッション管理**: 作業状態の保存・復元、関連ドキュメントの自動提示
- **プロジェクト管理**: 複数プロジェクトの切り替え、類似プロジェクトの検索
- **ドキュメント操作**: Google Docs連携、目録への自動登録
- **目録管理**: セマンティック検索、Google Sheetsとの同期
- **知見管理**: RAGベースの知見蓄積・検索

## 必要環境

- Python 3.11以上
- Google CloudプロジェクトとOAuth 2.0認証情報
- RAGサーバー（ChromaDB互換）
- MCP Memory Server（任意）

## インストール

```bash
# リポジトリをクローン
git clone https://github.com/SpirrowGames/spirrow-prismind.git
cd spirrow-prismind

# パッケージをインストール
pip install -e .
```

## 設定

1. **設定ファイルのコピー:**
   ```bash
   cp config.toml.example config.toml
   ```

2. **Google OAuth認証情報の設定:**
   - [Google Cloud Console](https://console.cloud.google.com/)でプロジェクトを作成
   - Google Docs、Drive、Sheets APIを有効化
   - OAuth 2.0認証情報を作成（デスクトップアプリケーション）
   - `credentials.json`をダウンロードして設定ディレクトリに配置

3. **外部サービスの設定（`config.toml`内）:**
   - RAGサーバーのエンドポイント（ChromaDB互換）
   - MCP Memory Serverの接続情報（任意）

## 使用方法

### Claude Desktopでの使用

Claude Desktopの設定ファイル（`claude_desktop_config.json`）に追加:

```json
{
  "mcpServers": {
    "prismind": {
      "command": "spirrow-prismind",
      "env": {
        "PRISMIND_CONFIG": "/path/to/config.toml"
      }
    }
  }
}
```

### Claude Codeでの使用

Claude Codeの設定に追加:

```json
{
  "mcpServers": {
    "prismind": {
      "command": "spirrow-prismind",
      "env": {
        "PRISMIND_CONFIG": "/path/to/config.toml"
      }
    }
  }
}
```

## 利用可能なツール

### セッション管理
| ツール | 説明 |
|--------|------|
| `start_session` | セッション開始、前回の状態を復元 |
| `end_session` | セッション終了、引き継ぎ用に状態を保存 |
| `save_session` | セッションの中間保存 |
| `list_sessions` | プロジェクトの全セッションを一覧表示 |
| `delete_session` | 特定のセッションを削除 |
| `list_context_authors` | プロジェクトに保存済みのコンテキスト author（ロール）一覧 |

`start_session` / `end_session` / `save_session` / `delete_session` は任意の
`author` 引数を受け取ります。セッションキーに分割セグメントを追加し
（`prismind:session:{project}:{user}:{author}`）、1つの project+user に対し
author（ロール）ごとに独立したコンテキストを保持できます。`author` 空の場合は
従来のキー形式を維持します（後方互換）。

`start_session` / `end_session` / `save_session` / `update_session_progress` /
`delete_session` は任意の `thread` 引数も受け取ります。author のコンテキストを
thread ごとに別のキー名前空間（`prismind:thread_session:{project}:{user}:{author}:{thread}`）
に分割します。`thread` には `author` が必須で、空白だけの値と `:` を含む値は
拒否されます。`thread` 付きの場合、保存系ツールは解決後の
`partition: {user, author, thread}` を返し、`start_session` は `thread_state` を
返します：`found` / `none`（`partition` 付き。`none` は空の状態を返し、author
単位のレコードにはフォールバックしません）、または `unread`（ストアを読んで
いない。`partition` の代わりに `reason` と `resolved`）。`thread` なしの呼び出しは
従来どおりです。

`thread` 付きの場合、`author` はその user の登録済み identity に解決される必要が
あります（ADR-2026-05-29-11）。大文字小文字を区別せず、空白・`_`・`-` の連続を
同一視して照合し（`bohr`、` BOHR ` → `Bohr`）、明示した alias（`bohr_main` →
`Bohr`）も解決します。キーと `partition` は canonical 名を使います。未知または
曖昧な author は、session キーに触れる前に `success: false`、
`error_kind: "partition_not_found"`、`candidates`（曖昧なときは `collisions` も）
で失敗します。`unread` の早期 exit はこれより先に判定されます。`thread` なしの
呼び出しは author を生のまま使い、解決しません。

### プロジェクト管理
| ツール | 説明 |
|--------|------|
| `setup_project` | 新規プロジェクトのセットアップ |
| `switch_project` | 別のプロジェクトに切り替え |
| `list_projects` | プロジェクト一覧 |
| `update_project` | プロジェクト設定の更新 |
| `delete_project` | プロジェクトの削除 |

### ドキュメント操作
| ツール | 説明 |
|--------|------|
| `get_document` | ドキュメントの検索・取得 |
| `create_document` | 新規ドキュメントの作成 |
| `update_document` | 既存ドキュメントの更新 |

### 目録操作
| ツール | 説明 |
|--------|------|
| `search_catalog` | 目録の検索 |
| `sync_catalog` | 目録の同期（Sheets → RAG） |
| `check_document_links` | 文書リンクの読み取り専用検査：リンク切れ・死んだリンク・孤立・陳腐化・未検証・置換済みのまま生存・規約 v1.4 に合わないリンク・`decides[]` の構造の誤り・`decides` に無い msg の引用・ソースの `key` の重複（filesystem バックエンド専用）。`decides` を持つ `type: wiki` の `kind: thread` のソース項目に限り、`decides` がリストで各要素が mapping か、`msg` が存在し文字列か、`context` があるときリストか（要素の型は検査しない）、`sha` と `context` / `context_sha` のキーの組み合わせ、`sha` と `context_sha` が `sha256:` に小文字 16 進 64 桁を続けた形と完全一致するか、本文の `(src: …)` の `sN#msg-n` がその項目の `decides[].msg` か `decides[].context`（文字列の要素だけ）に入っているか、だけを検査する。それ以外の `decides` の形、`sources` のほかの項目（ただし `type: wiki` の文書では、mapping の項目の文字列の `key` がページ内で重複していないかを `duplicate_source_key` で検査します。`key` の形は検査しません）、§6.4 (a)/(b)/(d)、規約 v1.5 全体への適合は検査しない。所見が 0 件でも §6.2.1 への適合は保証しない |

### 知見操作
| ツール | 説明 |
|--------|------|
| `add_knowledge` | 知見の追加 |
| `search_knowledge` | 知見の検索 |
| `update_knowledge` | 既存知見の更新 |
| `get_knowledge` | ID で知見を 1 件読む(「無い」と「読めない」を区別) |
| `delete_knowledge` | 共有の知見を ID で削除する(`project` / `category` で安全確認できる)。誰が呼べるかは経路によります(下表) |

**知見を削除できる呼び出し**(T-prismind-delete-knowledge-restoration、裁定 A msg-829。その「enforce_principal の off／on」は設定ではなく、下の transport のモードに当たります。msg-898 / msg-901)

| 経路 | 条件 | 結果 |
|------|------|------|
| stdio(`MODE_STDIO`) | 使える `user_name` が設定されている | principal は `user_name`。削除できる。違う `user` を付けると `user_mismatch` |
| stdio(`MODE_STDIO`) | `user_name` が無い・空・空白だけ | `principal_required` で拒否する。何も削除しない |
| legacy TCP/SSE app(`MODE_LEGACY`) | principal 無し | ID だけで削除できる。`user` は渡さない。`delete_knowledge.unauthenticated-legacy` のログを出す |
| principal socket(`MODE_PRINCIPAL`) | principal 無し | `principal_required` で拒否する。何も削除しない |
| principal socket(`MODE_PRINCIPAL`) | principal あり | 削除できる。違う `user` を付けると `user_mismatch` |

削除が許可された場合、作成者で行を絞ることはありません。`enforce_principal` という設定はありません。legacy TCP/SSE app が動いている間は、principal socket を有効にしても principal 無しの削除は止まりません(同じホストのプロセスは legacy app から削除できます)。止まるのは Phase 2b で legacy mode を外したときです(完了条件は T-prismind-session-user-from-authenticated-principal msg-864)。deploy されている unit(`deploy/spirrow-prismind.service`)は SSE app を `--host 127.0.0.1` で起動するので、そこでは legacy 経路に届くのは Prismind のホスト上のプロセスに限られます。

### 進捗管理
| ツール | 説明 |
|--------|------|
| `get_progress` | プロジェクト進捗（フェーズ・タスク）取得 |
| `add_task` | 新規タスク追加 |
| `get_task` | 単一タスク詳細取得 |
| `update_task` | タスク更新（名前・説明・ステータス・優先度・フェーズ移動） |
| `delete_task` | タスク削除（blocked_by参照の自動クリーンアップ） |
| `update_task_status` | タスクステータス更新 |
| `start_task` | タスクを進行中に設定 |
| `complete_task` | タスクを完了に設定 |
| `block_task` | タスクをブロック状態に設定 |

## アーキテクチャ

```
┌──────────────────────────────────────────────────────────────┐
│                       MCP Server                             │
│  ┌────────────────────────────────────────────────────────┐  │
│  │                        Tools                           │  │
│  │  ┌─────────┐ ┌─────────┐ ┌─────────┐ ┌─────────┐      │  │
│  │  │ Session │ │ Project │ │Document │ │Knowledge│ ...  │  │
│  │  └────┬────┘ └────┬────┘ └────┬────┘ └────┬────┘      │  │
│  └───────┼──────────┼──────────┼──────────┼─────────────┘  │
│          │          │          │          │                 │
│  ┌───────┴──────────┴──────────┴──────────┴─────────────┐  │
│  │                    Integrations                       │  │
│  │  ┌────────┐ ┌────────┐ ┌────────┐ ┌────────┐         │  │
│  │  │  RAG   │ │ Memory │ │  Docs  │ │ Drive  │         │  │
│  │  │ Client │ │ Client │ │ Client │ │ Client │         │  │
│  │  └────┬───┘ └────┬───┘ └────┬───┘ └────┬───┘         │  │
│  └───────┼──────────┼──────────┼──────────┼─────────────┘  │
└──────────┼──────────┼──────────┼──────────┼────────────────┘
           │          │          │          │
           ▼          ▼          ▼          ▼
      ┌────────┐ ┌────────┐ ┌────────────────────┐
      │ChromaDB│ │ Memory │ │    Google APIs     │
      │  RAG   │ │ Server │ │ Docs/Drive/Sheets  │
      └────────┘ └────────┘ └────────────────────┘
```

## 開発

### セットアップ

```bash
# 開発用依存関係を含めてインストール
pip install -e ".[dev]"
```

### テスト

```bash
pytest
```

### コード品質

```bash
# コードフォーマット
ruff format .

# Lint & 自動修正
ruff check --fix .
```

## コントリビューション

プルリクエストを歓迎します！

1. リポジトリをフォーク
2. フィーチャーブランチを作成 (`git checkout -b feature/amazing-feature`)
3. 変更をコミット (`git commit -m 'Add some amazing feature'`)
4. ブランチにプッシュ (`git push origin feature/amazing-feature`)
5. プルリクエストを作成

## ライセンス

MIT License - 詳細は [LICENSE](LICENSE) ファイルを参照してください。

## 関連プロジェクト

- [Model Context Protocol](https://modelcontextprotocol.io) - プロトコル仕様
- [MCP Servers](https://github.com/modelcontextprotocol/servers) - MCP公式サーバー実装
