<!-- translated-from: docs/upgrading-to-2.0.md sha256:b84b732d39cf5606b583b13050977de841e49c011ce61c27540ce5202ea0b8c4 -->

> この文書は [docs/upgrading-to-2.0.md](../upgrading-to-2.0.md) の日本語訳です。内容が食い違うときは英語版が正です。

# 1.x から 2.0 への移行

[README](../../README.ja.md) | [English](../upgrading-to-2.0.md) | **日本語**

2.0 も、依頼を受けてからレビュー済みの変更にするまでを受け持つ点は同じです。変わったのは、工程の順序を
コマンド自身が守ること、書き込む実行に見張りが付くこと、判断がすべて記録されることです。頼み方は
これまでどおり、ふだんの言葉で構いません。使う側で変わるのは次の点です。

- テストの動かし方を、一度だけ伝える必要があります。
- 設定ファイルは変換され、そのあと 1.x では読めません。
- 1.x で途中だった作業は引き継がれません。
- ほとんどのコマンドの名前が変わりました。自分で打つ人だけに関係します。

<a id="before-you-upgrade"></a>

## 移行の前に

1. **途中の作業を終えるか、やめます。** 2.0 は 1.x のワークフローや Project を続けられません。1.x の
   セッションも閉じてください。開いたままだと、変換後の設定を読み取れず、既定値のまま動くことがあります。
2. **CLI を確かめます。** 書き込むロールには Claude Code か Codex が要ります。ネイティブの Windows で
   書き込めるのは Claude Code だけです。Codex はそこでもレビューはできます。Antigravity の `agy` は、
   実装も修正もレビューもできなくなりました。
3. **テストのコマンドを調べておきます。** `npm test` や `python -m pytest` などです。

<a id="upgrade"></a>

## 移行する

```bash
claude plugin marketplace update dev-orchestra   # Claude Code
claude plugin update dev-orchestra
codex plugin marketplace upgrade                 # Codex
codex plugin add dev-orchestra@dev-orchestra
```

チェックアウトで入れた場合は `git pull` です。コピーで入れたなら、インストール用のスクリプトをもう一度
実行します。そのあと**新しい**セッションを開きます。前のセッションを再開すると、1.x のワークフローの
ディレクトリで続きを始めてしまいます。

1. `dev-orchestra config show` を頼みます。ここで設定が変換され、何がどうなったかが表示されます。
2. テストの動かし方を伝えます。
   `dev-orchestra config set tests.commands '[["npm", "test"]]' --note '…'` で記録されます。リポジトリが
   いくつもあるなら `tests.repositories` を使います（[設定](configuration.md#every-key)）。
3. `dev-orchestra doctor` を頼みます。返答の言語のフックが stale と出たら、`dev-orchestra hooks install` を
   実行します。

<a id="your-configuration"></a>

## 設定ファイル

1.x のファイルは、それを読む最初の 2.0 のコマンドが、その場で一度だけ書き換えます。元のファイルは隣に
残ります。グローバルの設定は `config.1x.yaml`、プロジェクトの設定は `.dev-orchestra.1x.yaml` です。
変えたキーと、引き継げなかったキーを、理由と一緒に表示します。引き継げなかったものは、新しいファイルの
先頭にも書きます。コメントは引き継がれません。1.x に戻すときは、元のファイルを戻します。

`.dev-orchestra.yaml` をチームでコミットしているなら、全員で同時に移ってください。変換したファイルの
設定は、1.x のままの人には効きません。

| 1.x | 2.0 |
| --- | --- |
| `architect`、`implementer` | `roles.architect`、`roles.implementer` |
| `review_fixer` | `roles.fixer` |
| `orchestrator` | `roles.fix_checker`。指揮をとるのは、話しかけているセッションそのものです |
| `review.max_review_iterations` | `review.code.max_iterations` |
| `optimization.level` | `review.max_findings`（`aggressive` は 4、`balanced` は 6、`quality` は 10） |
| `progress.updates`、`progress.interval_seconds` | `progress.wait_seconds` |
| `design.require_approval: true` | `gates.level: B` |
| `design.require_approval: auto` か `false` | なし。`gates.level` は、設定しなければ `C` です |

**`gates.level` を確かめてください。** 既定の `C` では、小さくて安全な計画を、モデルが代わりに承認することが
あります。すべての計画を自分で承認するなら `B` にします。

次のものは、2.0 が自分で決めるか、当たる工程がないため、なくなりました。レビュアーの `when`、
`high_risk_model`、`relevance`。`model_tiers`。`optimization.auto_tier`、`low_risk_max_files`、
`low_risk_max_lines`、`skip_unneeded_roles`、`narrow_re_reviews`、`risk_judge`。`risk_judge` と
`units_judge` のブロックと、その予算と制限時間。`design.resume`。`review.start_before_tests`。
`workspace.stale_notice_days`。`instructions.orchestrator`。`projects.dir`。

知らないキーや使えない値があると、読み飛ばさずに `start` が止まるようになりました。

<a id="commands"></a>

## コマンド

| 1.x | 2.0 |
| --- | --- |
| `config setup`、`config reset` | `config set preset …`、またはセッションで頼む。対話式の設定はなくなりました |
| `config set KEY VALUE` | 同じ。自分の言葉を `--note` に付けます |
| `config validate`、`config path` | `doctor`、`config show` |
| `config suggest-roles` | なし |
| `reviewer add`、`set`、`remove`、`list` | `reviewers` か `reviewers_extra` を編集します。一覧は `config show` で見られます |
| `model list` | なし。family はいちばん新しいモデルに従います（[設定](configuration.md#roles-and-reviewers)） |
| `design questions` | `questions ask`、`record`、`answer`、`show` |
| `run architect` | `design` |
| `run implementer` | `implement`。テストが落ちたあとは `implement --repair` |
| テストを実行してから `state record test` | `test` |
| `review snapshot`、`review run`、`review consolidate` | `review` |
| `review run --design` | `design review` |
| `review triage` | `triage`、計画には `triage --design` |
| `review fix-brief`、`run review_fixer` | `fix` |
| `review show`、`review status`、`summary` | `status` と、`.ai/workflows/<id>/reviews/` のレポート |
| `workflow accept`、`workflow check-accepted` | `accept`。マージの前の照合に代わるものはありません |
| `workflow list`、`use`、`remove` | なし。`--workflow ID` で指定します |
| `units …` | 分けて作ってまとめるところまで `implement` がします。1つだけやり直すのは `implement --unit NAME` |
| `tokens show`、`budget show`、`optimization report` | `report metrics` |
| `state …`、`budget consume`、`progress record` | なし。各コマンドが自分で記録します |
| `project init`、`list`、`project task …` | `project save`、`project show`、`task confirm`、`accept`、`update`、`reject` |
| `agent …` | なし。担当の一覧は `config show` で見られます |

新しいものは、`drive`（工程を続けて進め、判断が要るところで止まる）、`review range`、`review changes`、
`release sweep`、`release check`、`cast set`、`intervene`、`stop clear` です。終了コードも変わりました。
一覧は [SKILL.md](../../skills/dev-orchestra/SKILL.md) にあります。

自分で書いたプロンプトでロールを動かすことと、レビュアーを1人だけ動かすことは、できなくなりました。

<a id="your-records"></a>

## 記録

2.0 も同じ `.ai/` を使い、1.x が残したワークフローと Project は無視します。ファイルとして読むことも、
消すこともできます。設定ディレクトリの `verified/<provider>-resume.json` も使わなくなったので、消して
構いません。

<a id="your-scripts"></a>

## 自分のスクリプト

`--json` のキーは、どのコマンドも 1.x と違います。環境変数 `DEV_ORCHESTRA_CONFIG`、`DEV_ORCHESTRA_HOME`、
`DEV_ORCHESTRA_WORKFLOW`、`DEV_ORCHESTRA_SESSION`、`DEV_ORCHESTRA_NO_USER_PROVIDERS` の意味は同じです。

<a id="your-own-adapters"></a>

## 自作のアダプター

- import するのは `orchestra.providers.base` です。以前は `orchestrator.providers.base` でした。
- `build_command` はキーワード `role` を受け取る必要があります。`run` や `command_line` を上書きしているなら、
  それも同じです。上書きした `_launch` は `command_kwargs` を受け取ります。
- `resume_*` のメンバー、引数 `resume_session`、`session_init` はなくなりました。毎回、CLI の新しい
  セッションを始めます。
- 実装と修正は担当できなくなりました。

読み込めなかったアダプターと、その理由は `doctor` が示します。最小の例は
[自分の CLI](configuration.md#your-own-cli) にあります。

<a id="going-back"></a>

## 1.x に戻す

2.0 で途中の作業を終え、元の設定ファイルを2つとも戻し、
[`1.x`](https://github.com/istb16/dev-orchestra/tree/1.x) ブランチから入れ直します。
