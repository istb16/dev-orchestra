# dev-orchestra

[![CI](https://github.com/istb16/dev-orchestra/actions/workflows/ci.yml/badge.svg)](https://github.com/istb16/dev-orchestra/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/istb16/dev-orchestra)](https://github.com/istb16/dev-orchestra/releases)
[![License: MIT](https://img.shields.io/github/license/istb16/dev-orchestra)](LICENSE)

[English](README.md) | **日本語**

> [!IMPORTANT]
> **ここで説明しているのは、まだリリースしていない dev-orchestra 2.0 です。** リリースまでは、下の
> インストールのコマンドで入るのは 1.x です（既定のブランチ
> [`1.x`](https://github.com/istb16/dev-orchestra/tree/1.x) から入ります）。1.x の説明はそちらの README を
> 見てください。2.0 を `main` のチェックアウトから試す方法は
> [CONTRIBUTING](CONTRIBUTING.md#trying-20-during-development) にあります。

**AI に、自分のコードをレビューさせない。**

Claude が作り、Codex が疑い、dev-orchestra がまとめる。

- **独立したレビュー** — 別々のモデルが、互いを見ずに同じ差分を確かめる
- **API キー不要** — いまログインしている CLI をそのまま使う
- **1 文で始まる** — 「ログイン API にレート制限を入れて」

Claude Code、Codex、Antigravity で動きます。始めるだけなら Claude Code ひとつで足ります。

![1.x での実際の実行を短く再生したアニメーション。「ログイン API にレート制限を入れて」という1文の依頼が、設計、設計レビュー、承認、実装、テスト、Claude と Codex の4つの独立したレビュー、トリアージ、修正を経て最終報告になる様子。テスト37件成功、指摘12件のうち採用5、却下3、重複4](https://raw.githubusercontent.com/istb16/dev-orchestra/1.x/docs/images/demo-ja.gif)

## すぐ試す

```bash
claude plugin marketplace add istb16/dev-orchestra
claude plugin install dev-orchestra@dev-orchestra
```

Claude Code の新しいセッションを開き、ふだんの言葉で頼みます。

> dev-orchestra で issue #12 を実装して

初回は、テストの動かし方を尋ねて記録します。そのテストが通るまで、完了とは扱いません。担当は
`standard` プリセットを、入っている CLI に合わせて決めます。ほかに `fast` と `quality` があります
（[設定](docs/ja/configuration.md)）。1.x から移る方は
[1.x から 2.0 への移行](docs/ja/upgrading-to-2.0.md)を読んでください。

紹介記事: [設計・実装・複数AIレビューを1文で回す dev-orchestra を公開してみた](https://tk3.biz/blog/2026-10-13-dev-orchestra-introduction/)
（何ができるか、codex-plugin-cc との違い、Claude Code だけでも使う意味）

## なぜ

自分の成果物を見直すモデルは、バグを生んだ思い込みまで共有しています。互いの意見を知らない
別々のモデルに同じ差分を読ませると、有用な形で食い違い、その食い違いに本物のバグがあります。
指摘は重複をまとめ、トリアージしてから直すので、修正役に届くのは短いリストです。

## 仕組み

指揮をとるのは、話しかけているセッションです。コマンドを動かし、指摘を仕分け、判断が要ることを
あなたに聞きます。各工程はロールが受け持ちます。ロールは、決められた CLI とモデルの新しい実行です。

| 工程 | 設定上のロール | 役割 |
| --- | --- | --- |
| 設計 | `architect` | 調査して計画を書く（読み取り専用）。その前に `questioner` が、依頼で決まっていないことを質問することもある |
| 設計レビュー | `design_reviewer` | 複数のレビュアーが、コードを書く前に、それぞれの観点で計画を読む |
| 承認 | あなた、または `approver` | 計画を承認する。小さくて安全な計画は、モデルが代わりに承認することがある（`gates.level` で変えられる） |
| 実装 | `implementer` | 承認された計画から、コードとテストを書く。独立した部分は同時に進められる |
| テスト | なし | あなたのテストのコマンドを、作業を始めたときのまま動かす |
| コードレビュー | `code_reviewer` | 複数のレビュアーが同じ凍結済みの差分を、読み取り専用で、互いを見ずに読む |
| 修正 | `fixer`、`fix_checker` | 採用した指摘だけを、専用の worktree で直す。そのあと別の担当が修正を確かめる |
| 受け入れ | あなた | あなたの言葉で作業が終わり、記録に残る |

```mermaid
flowchart LR
    U[あなた] --> A[Architect<br/>読み取り専用]
    A --> DR[設計レビュー]
    DR --> G{承認}
    G --> I[Implementer]
    I --> T[テスト]
    T --> S[[スナップショット凍結]]
    S --> R1[Reviewer 1]
    S --> R2[Reviewer 2]
    S --> R3[Reviewer N]
    R1 --> C[統合 + 重複排除]
    R2 --> C
    R3 --> C
    C --> TR[仕分け]
    TR -->|採用した指摘のみ| F[Fixer]
    F --> FC[修正の確認] --> T
    TR -->|残りなし| ACC{受け入れ}
```

どのレビュアーが要るかは、計画に出てくるパスと、安価な判定役のモデルで決まります。ログインや決済のような
危険なパスの変更には、必ず security のレビュアーが付きます。担当は、issue 1件にかけてよい費用
（`budget.issue_usd`）に収まるように選びます。

すでにあるコミット（`review range A..B`）、コミット前の変更（`review changes`）、前のタグからのすべて
（`release sweep`）のレビューもできます。互いに依存する複数のタスクを、1つの Project として進めることも
できます（試験的）。

### 何を守るか

- 書き込むロールは push できないようにしています。Linux、macOS、WSL では CLI 自身の sandbox の中で動きます。
  ネイティブの Windows では、シェルで動かせるのはあなたのテストのコマンドだけです。
- 許された範囲の外が変わると、あなたが確かめるまですべてが止まります。
- Claude と Codex のレビュアーが読み取り専用なのは、プロンプトでの約束ではなく、CLI の制限によるものです。
- テストの sandbox では**ありません**。`test` は、ロールが書いたコードをあなたの権限で動かします。あなたの
  ファイルや認証情報にも手が届きます。また、承認の記録は誰に聞いたかを残すもので、証明ではありません。

## 必要なもの

- **Python 3.11 以上**（標準ライブラリのみ）。`python3` で、または自動で選ぶ `bin/dev-orchestra[.ps1]` で実行します
- **git**
- **ログイン済みの Claude Code か Codex**: [Claude Code](https://claude.com/claude-code)（`claude`）、または
  [Codex CLI](https://developers.openai.com/codex/cli)（`codex`）。両方あれば、2つのベンダーからレビューを受けられます

| | 設計 | レビュー | 実装、修正 |
| --- | --- | --- | --- |
| Claude Code | できる | できる | できる |
| Codex | できる | できる | Linux、macOS、WSL でできる。ネイティブの Windows では、sandbox がコマンドの通信を止めないため、できない |
| Antigravity CLI（`agy`） | 警告付きでできる。読み取り専用のモードがない | できない | できない |

Linux、macOS、Windows（ネイティブ）で CI を回しています。認証情報は要求も保存も出力もしません。

## インストール

Claude Code は[すぐ試す](#すぐ試す)のとおりです。セッションの中からなら
`/plugin marketplace add istb16/dev-orchestra`、続けて `/plugin install dev-orchestra@dev-orchestra` です。

**Codex:**

```bash
codex plugin marketplace add istb16/dev-orchestra
codex plugin add dev-orchestra@dev-orchestra
```

**Antigravity:** リポジトリをクローンして plugins フォルダにリンクし、Antigravity を再起動します。

```bash
git clone https://github.com/istb16/dev-orchestra.git
cd dev-orchestra
./install/install.sh --antigravity    # Windows では .\install\install.ps1 -Antigravity
```

リンクで入れるとチェックアウトの今のブランチがそのまま読み込まれるので、信頼できないブランチを
見るときは `--copy` か別の worktree を使ってください。`install.sh` をオプションなしで実行すると
`~/.claude/skills/` にスキルをリンクし、`--codex` を付けると Codex 向けの案内を加えます。
`--project PATH` を付けると、どちらも1つのプロジェクトだけに入ります。

2.0 は Claude Code で使うことを前提に開発しています。Codex と Antigravity では、コマンドをホスト自身の
sandbox の外で動かす必要があります。返答の言語を守らせるフックは、Claude Code でだけ動きます。

## もっと知る

`dev-orchestra doctor` で CLI、設定、フック、記録を確かめられます。`dev-orchestra status` は、作業が
いまどこにいて、次に何をするかを示します。どのコマンドにも `--help` があります。プラグインで入れた場合、
`dev-orchestra` が `PATH` に入るのは Claude Code の Bash ツールの中だけです。ターミナルでは、チェックアウトの
`bin/dev-orchestra`（Windows は `bin/dev-orchestra.ps1`）を実行します。

| ドキュメント | 答えている問い |
| --- | --- |
| [docs/ja/configuration.md](docs/ja/configuration.md) | 設定の置き場所、プリセット、すべてのキー、プロジェクトの設定に書けないもの |
| [docs/ja/upgrading-to-2.0.md](docs/ja/upgrading-to-2.0.md) | 1.x から何が変わったか、どのコマンドが何に代わったか、何をすればよいか |
| [skills/dev-orchestra/SKILL.md](skills/dev-orchestra/SKILL.md)（英語） | すべてのコマンドの終了コードと次の一手、指揮をとるモデルが守る決まり |
| [docs/v2/design.md](docs/v2/design.md)（英語） | 2.0 がこの作りになっている理由と、セキュリティの考え方 |
| [1.x のドキュメント](https://github.com/istb16/dev-orchestra/tree/1.x/docs/ja/references) | 1.x の詳しい説明 |

## アップグレード

```bash
claude plugin marketplace update dev-orchestra # Claude Code: refreshes the catalog only,
claude plugin update dev-orchestra             # so update the plugin too, then restart
codex plugin marketplace upgrade               # Codex: re-fetches the snapshot only,
codex plugin add dev-orchestra@dev-orchestra   # so add it again to install it
```

マーケットプレイスを更新するまでは、`claude plugin update` だけを実行しても「すでに最新」と表示されます。
逆にマーケットプレイスの更新だけでは、入っている版は変わりません。両方を実行してください。

チェックアウト導入は `git pull` で更新します。
Antigravity はチェックアウトで `git pull` し、Antigravity を再起動します。コピーで入れた場合
（`--copy`、`agy plugin install`、`ln -s` がコピーになる Git Bash での `install.sh`）はチェックアウトに
追従しないので、`git pull` のあとに入れたときと同じコマンドをもう一度実行します。
設定、成果物、コマンドはメジャーバージョン内で互換を保ちます（[互換性](#互換性)）。対応が必要な変更は
`CHANGELOG.md` に明記します。1.x から 2.0 に移るときは、先に
[1.x から 2.0 への移行](docs/ja/upgrading-to-2.0.md)を読んでください。

## アンインストール

```bash
dev-orchestra hooks uninstall   # the reply-language hooks in your Claude Code settings, if any
claude plugin uninstall dev-orchestra
codex plugin remove dev-orchestra@dev-orchestra
```

返答の言語のフックを入れていれば、プラグインを外す前に `dev-orchestra hooks uninstall` で
Claude Code の設定から外してください。設定は残ります。2.0 の内部の記録ごと消すなら
`~/.config/dev-orchestra`（Windows は `%APPDATA%\dev-orchestra`）を、成果物も消すならプロジェクトごとに
`.ai/` を削除してください。
チェックアウト導入には `install/uninstall.sh`（Windows は `.ps1`）があります。
Antigravity は `./install/uninstall.sh --antigravity`（Windows は `-Antigravity`）のあと、再起動します。

## 互換性

[セマンティックバージョニング](https://semver.org/lang/ja/)に従います。約束の対象に挙げたものを壊す変更は
メジャー、追加はマイナー、修正はパッチです。対応が必要な変更は `CHANGELOG.md`
（[Keep a Changelog](https://keepachangelog.com/ja/1.1.0/)）に明記します。ここに書くのは 2.x の約束です。
1.x からの変更は [1.x から 2.0 への移行](docs/ja/upgrading-to-2.0.md)にあります。

約束の対象:

- **設定の形式**（`version: 2`）: [設定](docs/ja/configuration.md)に載せたすべてのキーと、それが受け付ける値。
  キーは追加されることがありますが、消したり、名前を変えたり、意味や型を変えたりはしません。正しいファイルは
  正しいままです。既定値やプリセットの担当は、マイナーバージョンで変わることがあり、そのときは Changed に
  旧い値と新しい値を書きます。
- **`dev-orchestra` のコマンド、そのフラグと終了コード**: `--help` と
  [SKILL.md](skills/dev-orchestra/SKILL.md) の表にあるもの。追加されることはありますが、消えたり意味が
  変わったりはしません。
- **環境変数** `DEV_ORCHESTRA_CONFIG`、`DEV_ORCHESTRA_HOME`、`DEV_ORCHESTRA_WORKFLOW`、
  `DEV_ORCHESTRA_SESSION`、`DEV_ORCHESTRA_NO_USER_PROVIDERS`。
- **すべてのコマンドの `--json` 出力**: キーは追加されることがありますが、消したり、名前を変えたり、型を
  変えたりはしません。`notes`、`warnings`、`problems` などの中の文は文章であり、対象外です。
- **`.ai/` の記録**: 2.x のある版が `.ai/workflows/<id>/` に書いたものは、あとの版でも読めます。形式は
  追加だけで変わります。書くのはコマンドだけです。手で直すと、検出して報告します。
- **組み込みのアダプターがすること**（claude、codex、agy、mock）: それぞれが担当できるロール、読み取り専用の
  強制、実行が記録するもの。各 CLI に渡すフラグは対象外です。
- **自作のアダプターが頼るもの**: `<設定ディレクトリ>/providers/`（`DEV_ORCHESTRA_HOME` を設定したときは
  `$DEV_ORCHESTRA_HOME/providers/`）にある各 `<name>.py` が、`Provider` を返す
  `build_provider(executable=None)` を定義すること。名前が `^[a-z0-9][a-z0-9._-]*$` に合い、`base` では
  ないこと。組み込みの名前は断られること。並べた順で最初のファイルが勝つこと。読み込みの失敗は `doctor` が
  報告し、止まりはしないこと。`DEV_ORCHESTRA_NO_USER_PROVIDERS` ですべてを読み飛ばせること。さらに、import の
  場所 `orchestra.providers.base` と、[自分の CLI](docs/ja/configuration.md#your-own-cli) の最小の例が
  そこから使うもの、その例が定義するか呼ぶメンバー。
- **返答の言語のフックがすること**: Claude Code のユーザー設定に加えるのは、`hooks install` を実行したときだけ
  です。そこでは自分のエントリだけを変え、`hooks uninstall` で外します。フックは `language.reply` が設定されて
  いるときだけ、dev-orchestra を使ったセッションでだけ動き、委譲した実行の中では動きません。1つの返答を
  止めるのは多くても1回で、エラーのときは何も出力しません。
- **必要な Python の最低バージョンと対応プラットフォーム**: 引き上げたり外したりするのはメジャーバージョンです。

対象外で、マイナーバージョンで変わることがあるもの:

- **`Provider` 基底クラスの残りの部分**とその周辺の型。この変更は `CHANGELOG.md` で **User adapters** から
  始まる項目に書きます。
- **すべてのコマンドの人向けの出力**。プログラムから使うときは `--json` を読んでください。
- **作業にどのレビュアーが付くか**、そのもとになる費用の見積もり、`design delegate` がどんなときに承認を
  あなたに任せるか。
- **`scripts/` の保守用スクリプト**（`smoke_live.py` など）と、それらが設定ディレクトリに書く `verified/` の記録。
- **`scripts/orchestra/` 以下のモジュール**の Python API としての使い方。ただし上の、自作のアダプターが
  頼るものは除きます。
- **`skills/dev-orchestra/SKILL.md` とプロンプトの文面**。
- **内部の記録**: 設定ディレクトリの `repos/` と `*.lock`。`.ai/` の中の `jobs/<id>.stop`、`.ai/agy-prompt-*`、
  書き込みが経由する `.tmp-*.part`、`.ai/.gitignore`。
- **`DEV_ORCHESTRA_MOCK_*`** と **`DEV_ORCHESTRA_TEST_*`**（テスト用の仕組み）、**`DEV_ORCHESTRA_DELEGATED`**
  （dev-orchestra が起動したプロセスに付ける印）。
- **試験的な間の Project**: `project` と `task` のコマンドとその `--json`、ワークスペースの `projects/`。

## コントリビュート

issue と pull request を歓迎します。詳細は `CONTRIBUTING.md`（英語）を参照してください。セキュリティ上の
問題の報告方法もそこにあります（公開issueは立てないでください）。とくに、**CLIがフラグやモデル名を
変更したときの adapter 修正**が最も価値の高い貢献です。

## ドキュメントの言語方針

スキルは、AI モデルが最もよく読める英語で書きます。README、設定の説明、移行の手引きには英語版と日本語版が
あります（日本語版は [docs/ja/](docs/ja/)）。内容が食い違うときは英語版が正です。

## ライセンス

MIT — `LICENSE` を参照してください。
