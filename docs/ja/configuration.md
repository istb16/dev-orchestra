<!-- translated-from: docs/configuration.md sha256:019f750658a4a597ad1ab3cf288befe683d85b7403c7cb9d1111ba0f4b81c705 -->

> この文書は [docs/configuration.md](../configuration.md) の日本語訳です。内容が食い違うときは英語版が正です。

# 設定

[README](../../README.ja.md) | [English](../configuration.md) | **日本語**

- [設定の置き場所](#where-the-settings-are)
- [見る・変える](#showing-and-changing-them)
- [プリセット](#presets)
- [ロールとレビュアー](#roles-and-reviewers)
- [すべてのキー](#every-key)
- [プロジェクトの設定に書けないもの](#what-a-project-file-may-not-set)
- [環境変数](#environment-variables)
- [自分の CLI](#your-own-cli)

必ず要る設定は1つだけ、テストを動かすコマンドです。これがないと `start` は始めません。

```yaml
version: 2
preset: standard
tests:
  commands:
    - [python, -m, pytest]
```

<a id="where-the-settings-are"></a>

## 設定の置き場所

| ファイル | 場所 |
| --- | --- |
| グローバル | `~/.config/dev-orchestra/config.yaml`。Windows では `%APPDATA%\dev-orchestra\config.yaml` |
| プロジェクト | リポジトリの最上位の `.dev-orchestra.yaml`（`.yml`、`.json` も可） |

プロジェクトの設定は、グローバルの設定にキーごとに重なります。リストは、下のリストを丸ごと置き換えます。
書くのは変えたいものだけです。残りはプリセット、その次に組み込みの既定値に従います。`null` は下の値を
そのまま使うという意味です。ただし `language.reply: null` と、モデルの `effort: null` は、下の値を取り消します。

ファイルには `version: 2` と書くか、version を書きません。1.x のファイルは、2.0 が初めて読むときに変換
されます（[1.x から 2.0 への移行](upgrading-to-2.0.md#your-configuration)）。知らないキーや使えない値が
あると、`start` はそれを示して止まります。

ロールとテストのコマンドは、作業を始めたときのものが最後まで使われます。変更は次の `start` から効きます。

<a id="showing-and-changing-them"></a>

## 見る・変える

```bash
dev-orchestra config show     # いまの設定と、それがどこから来たか
dev-orchestra config set preset fast --note 'fast にして'
dev-orchestra config set tests.commands '[["npm", "test"]]' --note 'npm test でよい'
dev-orchestra config set language.reply ja --scope project --note 'ここでは日本語で'
```

セッションで「テストは `npm test` で動かして」と頼んでも構いません。`config set` は `--note` であなたの
言葉をそのまま受け取り、誰が頼んだかの記録に残します。リストのリストや入れ子の値は JSON で書きます。
コメントのあるファイルは、`--drop-comments` を付けない限り書き換えません。ファイルを手で直しても構いません。

<a id="presets"></a>

## プリセット

`preset` はグローバルの設定にだけ書けます。どれも入っている CLI に合わせます。Claude Code だけなら、
全員が Claude になります。

| | `fast` | `standard`（既定） | `quality` |
| --- | --- | --- | --- |
| 設計 | Opus | Opus | Opus、effort は `high` |
| 実装、修正 | Sonnet | Opus | Opus、effort は `high` |
| 修正の確認 | Sonnet | Sonnet | Opus |
| 設計レビュー | 危険な変更のときと、頼んだときだけ | する | する。候補のレビュアーが増える |
| Codex のレビュアー（入っていれば） | `sol`、effort は `medium` か `low` | `sol`、effort は `high` | `sol`、effort は `high` |
| レビュアー1人に求める指摘の数 | 4 | 6 | 10 |
| 修正のあと、変更全体をもう一度見る | しない | する | する |

<a id="roles-and-reviewers"></a>

## ロールとレビュアー

```yaml
roles:
  implementer:
    provider: claude
    model:
      family: sonnet
      version: latest
      effort: high
reviewers_extra:
  - id: codex-performance
    provider: codex
    model:
      family: sol
      version: latest
      effort: medium
    role: performance
```

- **`roles.<role>`** は、ロール1つの担当を決めます。`provider`（`claude`、`codex`、`agy`、または
  [自分の CLI](#your-own-cli)）、`model`、`options` を書きます。ロールは `architect`、`questioner`（書かなければ
  `architect` と同じ）、`implementer`、`fixer`、`fix_checker`、`judge_cast`、`approver` と、
  `design_reviewer`、`code_reviewer`、`sweep_reviewer` です。最後の3つは、その工程のレビュアー全員を
  1つのモデルにします。ファイルで1項目でも書いたロールは、プリセットに従わなくなります。
- **`model.family`** は名前で書き、アダプターがいちばん新しいモデルに読み替えます。Claude なら `opus`、
  `sonnet`、`haiku`、`fable`、Codex なら `sol`、`astra`、`recommended-coding` です。決まったモデルに固定する
  ときは `version: pinned` と `id` を書きます。`effort` は `low`、`medium`、`high`、`xhigh`、`max` の
  どれかで、書かなければ CLI に任せます。
- **`reviewers`** はコードのレビューができる担当の一覧、`review.design.reviewers` は計画のレビューができる
  担当の一覧です。全員が1回ずつ動くのではなく、ここから選びます。作業ごとに必要な観点（コードなら
  `correctness`、`callers`、`tests`。パスや判定役が求めれば増える）を決め、それぞれをいちばん合う担当に
  割り当てます。中心の観点は、書いた側とは別のベンダーに割り当てます。
- **`reviewers_extra`** と `review.design.reviewers_extra` は、一覧を置き換えずに足します。
- 担当には `id`、`provider`、`model`、`role`（`general`、`security`、`test`、`architecture`、`performance`、
  または自分で決めた言葉）を書きます。`instructions` も書けます。
- **`options`** はアダプターに渡ります。Claude は `tools`、`permission_mode`、`output_format`、`idle_timeout`、
  `args`、Codex は `sandbox`、`approve`、`args`、agy は `skip_permissions`、`args` です。書き込むロールで
  使えるのは、push を防いだままにできるものだけです。使えないものは `start` が示します。

<a id="every-key"></a>

## すべてのキー

**G** は、グローバルの設定からだけ読むキーです。

| キー | 既定値 | 働き |
| --- | --- | --- |
| `version` | `2` | ファイルの形式 |
| `preset` **G** | `standard` | [プリセット](#presets)を参照 |
| `roles`、`reviewers`、`reviewers_extra` | プリセットのもの | [ロールとレビュアー](#roles-and-reviewers)を参照 |
| `tests.commands` **G** | なし。**必須** | `test` が動かすもの。コマンドのリストで、1つのコマンドは単語のリスト。シェルを通さず、順に実行する |
| `tests.guard` **G** | `true` | トークンと git の認証情報を環境から除いて動かす。`false` なら環境をそのまま渡す |
| `tests.repositories` **G** | `{}` | リポジトリごとの `commands` と `guard`。チェックアウトの絶対パスで書く |
| `gates.level` **G** | `C` | 誰が決めるか。`A`: 計画とレビュアーを自分で承認し、修正の前に指摘の仕分けも確かめる。`B`: 計画はすべて自分で承認する。`C`: 小さくて安全な計画は、モデル（`approver`）が承認することがある。結果の受け入れと push は、どの段階でも自分で決める |
| `budget.issue_usd` **G** | `21` | issue 1件にかけてよい費用（USD）。その 70% に収まるように担当を選ぶ。費用を理由に止めることはない |
| `design.ask_questions` | `false` | 計画の前の質問。`auto` は聞く価値があるときだけ、`true` は毎回、`grill` は1問ずつ掘り下げる |
| `design.max_question_rounds` | `2` | その質問の回数 |
| `review.design.enabled` | `true` | `false` なら、危険な変更でない限り計画をレビューしない。その計画は自分で承認する |
| `review.design.max_iterations` | `2` | 設計レビューの回数 |
| `review.design.reviewers`、`review.design.reviewers_extra` | プリセットのもの | [ロールとレビュアー](#roles-and-reviewers)を参照 |
| `review.code.max_iterations` | `2` | コードレビューの回数 |
| `review.re_review_severities` | `[critical, high]` | 採用したとき、修正のあとにもう一度レビューする重大度 |
| `review.max_findings` | プリセットのもの | レビュアー1人に求める指摘の数。`0` は上限なし |
| `review.incremental_rounds` | `true` | 2回目からは修正だけを読む |
| `review.whole_change_recheck` | プリセットのもの | 受け入れの前に、変更全体をもう一度見る |
| `review.parallel` | `true` | レビュアーを同時に動かす |
| `review.exclude` | lock ファイル、`dist/`、`vendor/` など | 中身をレビュアーに送らないファイル |
| `review.timeout_seconds` | `1800` | レビュー1回の制限時間 |
| `review.idle_timeout_seconds` | `300` | この秒数だけ何も出さない実行を終わらせる。書き込む実行は短くても 1200 |
| `review.context.max_chars` | `400000` | これより大きい変更は、一部だけ見るのではなく断る |
| `review.context.inline_chars` | `400000` | そのうちプロンプトに直接入れる量 |
| `review.context.surrounding` | `none` | `enclosing` なら、変更を囲む Python の関数やクラスも送る |
| `review.context.surrounding_chars` | `15000` | それで足してよい量 |
| `review.scope.max_chars` **G** | `30000` | 変えた名前を使っているコードを、どれだけ一緒に送るか |
| `review.scope.exclude` **G** | `[]` | その検索から外すパス |
| `optimization.high_risk_paths` | ログイン、決済、秘密情報など | 変更を危険とみなすパス。security のレビュアーが付き、強いモデルを使う |
| `optimization.security_paths` | API、ルーティング、リクエストなど | security のレビュアーを足すことがあるパス |
| `optimization.architecture_paths` | スキーマ、インターフェースなど | architecture のレビュアーを足すことがあるパス |
| `optimization.extra_high_risk_paths`、`optimization.extra_security_paths`、`optimization.extra_architecture_paths` | `[]` | 上の一覧を置き換えずに足す |
| `implementation.max_parallel` | `2` | 計画の部分をいくつ同時に作るか。最大 8 |
| `implementation.hub_paths` | `CHANGELOG*` | 最後のまとめの部分だけが触ってよいファイル |
| `implementation.unit_tests` | `worktree` | `after_merge` なら、部分ごとではなく、まとめたあとにテストする |
| `implementation.worktree_files` | `[]` | git が無視するファイルのうち、部分ごとの worktree にも写すもの |
| `run.timeout_seconds` | `architect` 1800、`implementer` 3600、`review_fixer` 1800 | そのロールの実行1回の制限時間 |
| `budgets.architect`、`budgets.architect_questions`、`budgets.implementer`、`budgets.review_fixer`、`budgets.fix_check`、`budgets.test` | 3、3、5、4、3、8 | 1つの作業で、それぞれ何回まで動かせるか |
| `budgets.cast_judge` **G**、`budgets.approver` **G** | 8、3 | 2つの判定役についての同じ上限 |
| `budgets.total_delegated_runs` | `40` | 1つの作業の実行の合計回数 |
| `budgets.max_runtime_seconds` | `14400` | 1つの作業の実行の合計時間 |
| `budgets.max_repeats_without_progress` | `2` | 同じ失敗がこの回数続いたら、やり直しをやめる |
| `budgets.session_idle_reset_seconds` | `21600` | この秒数だけ放置した作業は、上限を数え直す |
| `instructions.architect`、`instructions.implementer`、`instructions.review_fixer`、`instructions.reviewers`、`instructions.design_reviewers` | なし | そのロールへの決まった指示。文章か、リポジトリ内の `{file: path}`。レビュアーには、見るものを足すことしかできない |
| `providers.fallback_allow` **G** | 設定したすべてのベンダー | 失敗した実行を任せ直してよいベンダー。つまり、コードを見てよい相手 |
| `providers.preflight` **G** | `true` | `start` が先にログインを確かめる。少しだけトークンを使う |
| `fix.keep_rejected_content` **G** | `false` | 修正が許されていない編集をしたとき、秘密を伏せた写しを残す |
| `language.reply` | なし | 返答の言語。`ja` など。`hooks install` を実行すると、Claude Code がそれを守るようになる |
| `language.rewrite` | `true` | `false` なら、その言語での書き直しを求めない |
| `progress.wait_seconds` | `180` | `jobs wait` が待つ時間の既定。30 から 570 |
| `progress.quiet_notice_seconds` | `600` | この秒数だけ何も出ないジョブを「止まっているかもしれない」と知らせる。`0` なら知らせない |
| `workspace.dir` | `.ai` | 記録の置き場所。プロジェクトの設定では、リポジトリの中だけを指せる |

`run.timeout_seconds`、`budgets`、`instructions` では、fixer を `review_fixer` と書きます。

<a id="what-a-project-file-may-not-set"></a>

## プロジェクトの設定に書けないもの

プロジェクトの設定は、これからレビューするブランチと一緒に届くことがあります。そのため、手元で何を動かすか、
コードをどこに送るか、誰が決めるかは任せません。

- `preset` と、上で **G** を付けたキーは、無視するか断り、そのことを知らせます。
- `workspace.dir` は、リポジトリの外を指せません。
- 読むだけのロールは、ここから `args` を受け取りません。書き込むロールは、`args`、`permission_mode`、`tools`、
  `sandbox`、`approve` を受け取りません。書いてあると、その担当を断ります。
- agy のように読み取り専用を保証できない担当は、グローバルの設定でだけ選べます。
- 書けるもののうち、レビューの回数を減らすなど、確認をゆるめるものは、`start`、`config show`、`doctor` が
  知らせます。

<a id="environment-variables"></a>

## 環境変数

| 変数 | 働き |
| --- | --- |
| `DEV_ORCHESTRA_HOME` | グローバルの設定、自作のアダプター、2.0 の内部の記録を置く場所を変える |
| `DEV_ORCHESTRA_CONFIG` | グローバルの設定ファイルを変える |
| `DEV_ORCHESTRA_WORKFLOW` | コマンドの対象の作業。`--workflow` と同じ |
| `DEV_ORCHESTRA_SESSION` | 作業が属するセッション。ホストが ID を出さないときに使う |
| `DEV_ORCHESTRA_NO_USER_PROVIDERS` | `1` なら自作のアダプターを読み込まない |

1つの作業は、1つの置き場所で進めてください。ネイティブの Windows と WSL は別々の置き場所を持ち、片方で
始めた作業をもう片方で続けることはできません。

<a id="your-own-cli"></a>

## 自分の CLI

グローバルの設定の隣の `providers/` に、`mycli.py` のようなファイルを置きます。信頼するコードとして、
コマンドのたびに読み込まれます。更新しても消えません。

担当できるのは、読むだけのロールです。push を防げるのは Claude と Codex のアダプターだけなので、書き込む
ロールは断られます。レビューを担当するには、`status` が `verified` か `partial` の `read_only_enforcement()` も
要ります。その CLI が実行を読み取りだけに保つ、という申告です。

```python
"""Adapter for the ``mycli`` CLI. Verified against mycli 1.2.0."""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence

from orchestra.providers.base import (
    READ_ONLY_MODES,
    ModelCandidate,
    ModelResolutionError,
    Provider,
    ResolvedModel,
)


class MyCliProvider(Provider):
    name = "mycli"  # what `provider:` takes in config.yaml; must not be agy, claude, codex or mock
    display_name = "My CLI"
    executable = "mycli"

    fallback_models = (ModelCandidate("", "default", "CLI default", "builtin-fallback"),)
    fallback_updated = "2026-09-24"
    option_keys = ("args",)  # the `options` keys a role may set; validate_options refuses any other

    def resolve_latest(self, family: str) -> ResolvedModel:
        if family in ("", "default"):
            return ResolvedModel(self.name, "default", "latest", None, "mycli default", "cli-default")
        raise ModelResolutionError(
            "mycli: %r is not something the installed CLI vouches for; "
            "pin it with model.version: pinned and model.id" % family
        )

    def build_command(
        self,
        mode: str,
        resolved: ResolvedModel,
        cwd: str,
        extra_args: Sequence[str] = (),
        options: Optional[Dict[str, Any]] = None,
        role: Optional[str] = None,  # what the run is launched as; every adapter takes it
    ) -> List[str]:
        # The prompt arrives on stdin; plan and review must be read-only.
        command = [self.executable, "run", "--cwd", cwd]
        if mode in READ_ONLY_MODES:
            command.append("--read-only")
        if resolved.argument:
            command += ["--model", resolved.argument]
        command += self.option_args(options)
        command += list(extra_args)
        return command


def build_provider(executable: Optional[str] = None) -> MyCliProvider:
    return MyCliProvider(executable)
```
