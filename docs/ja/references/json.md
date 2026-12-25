<!-- translated-from: references/json.md sha256:38fef4fef201eb932f5859d1165f1eabae10daec698a2a2982335f40378b5cfd -->

> この文書は [references/json.md](../../../references/json.md) の日本語訳です。内容が食い違うときは英語版が正です。

<a id="json-output"></a>

# `--json` の出力

<!-- contents: start -->

**目次**

- [表の読み方](#reading-the-tables)
- [設定と準備](#configuration-and-setup)
  - [`config show`](#config-show)
  - [`config validate`](#config-validate)
  - [`config suggest-roles`](#config-suggest-roles)
  - [`model list`](#model-list)
  - [`reviewer list`](#reviewer-list)
  - [`doctor`](#doctor)
  - [`hooks status`](#hooks-status)
- [実行とジョブ](#runs-and-jobs)
  - [`run`](#run)
  - [`jobs list`](#jobs-list)
  - [`jobs show`](#jobs-show)
  - [`jobs wait`](#jobs-wait)
  - [`units status`](#units-status)
  - [`units merge`](#units-merge)
- [レビュー](#reviews)
  - [`review snapshot`](#review-snapshot)
  - [`review run`](#review-run)
  - [`review consolidate`](#review-consolidate)
  - [`review show`](#review-show)
  - [`review status`](#review-status)
  - [`design approve`](#design-approve)
  - [`design questions show`](#design-questions-show)
- [ワークフローの状態](#workflow-state)
  - [`status`](#status)
  - [`state show`](#state-show)
  - [`budget show`](#budget-show)
  - [`tokens show`](#tokens-show)
  - [`optimization report`](#optimization-report)
  - [`progress record`](#progress-record)
  - [`workflow list`](#workflow-list)
  - [`workflow show`](#workflow-show)
  - [`workflow accept`](#workflow-accept)
  - [`workflow check-accepted`](#workflow-check-accepted)
  - [`summary`](#summary)
- [Project](#projects)
  - [`project init`](#project-init)
  - [`project task new`](#project-task-new)
  - [`project list`](#project-list)
  - [`project show`](#project-show)
  - [`project task start`](#project-task-start)
  - [`project task link`](#project-task-link)
  - [`project task report`](#project-task-report)
  - [`project task confirm`](#project-task-confirm)
  - [`project task accept`](#project-task-accept)
  - [`project task reject`](#project-task-reject)
  - [`project task send-back`](#project-task-send-back)
  - [`project task hold`](#project-task-hold)
  - [`project task resume`](#project-task-resume)
- [エージェント](#agents)
  - [`agent list`](#agent-list)
  - [`agent show`](#agent-show)

<!-- contents: end -->

各コマンドが `--json` で出すものを 1 か所にまとめます。標準出力に出る値の型、そのトップレベルのキー、決まった値のどれかを取るキーの値です。対象は、[cli](cli.md) が `--json` を取ると挙げているコマンドです。コマンドが何をするか、文章の出力に何が出るかは cli にあります。

このうち何を約束するかは README の「互換性」にあります。キーは追加されることがありますが、消したり、名前を変えたり、意味や型を変えたりはしません。決まった値のどれかを取るキーについてここに挙げた値は保ちます。`notes` と `warnings` の中の文は文章であり、対象外です。

<a id="reading-the-tables"></a>

## 表の読み方

- 標準出力に出るのは JSON の値 1 つで、ほかのものをすべて標準エラーに出したあとに出します。見出しのすぐ下の行が **List**（項目ごとに 1 つのエントリ、それぞれオブジェクト）か **Mapping**（名前をキーにしたオブジェクトで、値はそれぞれオブジェクト）と言っていなければ、**オブジェクト**です。リストとマッピングでは、表は各エントリのキーを挙げます。
- 意味が **Only** で始まるキーは、そのときだけ出ます。ほかのキーは、表の下の文が例外を挙げていない限り、いつも出ます。`tests/test_json_keys.py` は各コマンドをこの表に照らして確かめます。いつも出るキーはすべて出ていること、テストが出ていると見たキーはすべてここに挙がっていることです。
- 型: `string`（文字列）、`integer`（整数）、`number`（整数または小数）、`boolean`（真偽値）、`object`（オブジェクト）、`list`（リスト）、そしてキーが空になりうるときの `null`。パスは `string` で、意味に相対と書いていなければ絶対パスです。時刻は UTC の `string` で、`2026-10-12T04:31:27Z` の形です。
- 入れ子のオブジェクトのキーは、短く挙げられるものはここに挙げます。それ以外は [cli](cli.md) のそのコマンドの節か、ここからリンクした文書にあります。パスの横の `*_real` キー（`global_real`、`path_real`、`record_real` など）は、Windows の Microsoft Store の Python のもとでのように、ファイルが実際には別の場所にあるときだけ出ます（[configuration](configuration.md)）。
- 報告するものができる前に断られたコマンド（使い方の誤り、断られた実行やラウンド）は、標準出力に何も出しません。理由は終了コードと標準エラーで分かります。

<a id="configuration-and-setup"></a>

## 設定と準備

<a id="config-show"></a>

### `config show`

Object.

| キー | 型 | 意味 |
| --- | --- | --- |
| `source` | string | 何を表示しているか。`effective (project: <path or none>, global: <path or none>)`、または `--scope` のレイヤーのファイル。 |
| `config` | object | 設定。マージしたもの、`--scope` のときはそのレイヤーのディスク上のとおりのもの。 |
| `providers` | object | 設定が参照するすべての provider をキーにし、それぞれどこから来ているか `{"kind", "path"}`（`kind` は `builtin` か `user`）、adapter のない名前は `null`。 |
| `preset` | object | 有効なプリセット。`name`（ないときは `null`）、`source`（`implicit`、`global`、`invalid`）、`notes`（文字列のリスト。フィットし直した点）。 |
| `project` | string or null | 有効なプロジェクトファイル。`--scope` では出ません。 |
| `global` | string or null | 有効なグローバルファイル。`--scope` では出ません。 |
| `reviewer_origins` | list of strings | コードのパネルの各席がどこに書かれたか（パネルの順）。`fit`、`global`、`project`、`global extra`、`project extra`。`--scope` では出ません。 |
| `design_reviewer_origins` | list of strings | Only: effective の表示で、フィットかファイルが design パネルを設定しているときだけ。その各席がどこに書かれたか（`fit design`、`global design`、`project design`、`global design extra`、`project design extra`）。コードのパネルから写した席はその席のラベル。 |
| `source_real` | string | Only: `--scope global` で、ファイルが別の場所にあるときだけ。 |
| `global_real` | string | Only: effective の表示で、グローバルファイルが別の場所にあるときだけ。 |

<a id="config-validate"></a>

### `config validate`

Object.

| キー | 型 | 意味 |
| --- | --- | --- |
| `valid` | boolean | 有効な設定が正しいかどうか。正しくなければ終了コードは 1。 |
| `problems` | list of strings | 正しくない理由。 |
| `warnings` | list of strings | 正しくなくはしないが、何かを断るか無視させるもの。[cli](cli.md#config) の `config validate` を参照。 |

<a id="config-suggest-roles"></a>

### `config suggest-roles`

Object. 注記は標準エラーにも出ます。

| キー | 型 | 意味 |
| --- | --- | --- |
| `root` | string | 一覧のルート。リポジトリ、またはリポジトリの外ならそのディレクトリ。 |
| `source` | string | ファイルの一覧の取り方。`git`（`git ls-files`）か `walk`。 |
| `files` | integer | 一覧にしたファイルの数。 |
| `truncated` | boolean | 一覧が上限で止まったかどうか。 |
| `notes` | list of strings | 一覧が自分について言うこと。 |
| `suggestions` | list | 提案するレビュアーごとに 1 つのオブジェクト。`role`、`id`、`provider`、`family`、`paths`（その `when.paths`）、`evidence`（文字列のリスト）、`matches`、`withheld_matches`（整数）。 |
| `skipped` | list | 提案しなかったロールごとに 1 つのオブジェクト。`role` と `reason`。 |
| `written` | string or null | `--write` が追記したプロジェクトファイル。`--write` がなければ `null`。 |

<a id="model-list"></a>

### `model list`

Mapping. provider 名をキーにし、知っているすべての provider（`--provider` のときはその 1 つ）。adapter が例外を送出したときは終了コードが 1 です。

| キー | 型 | 意味 |
| --- | --- | --- |
| `installed` | boolean | その CLI が PATH にあるかどうか。 |
| `version` | string or null | CLI のバージョン。入っていないか読めなかったときは `null`。 |
| `models` | list | 公開しているモデル。入っていなければ `[]`。`value`（CLI に渡すもの）、`family`、`label`、`source`（`cli-help`、`cli-catalog`、`cli-config`、`cli-default`、`builtin-fallback`）。 |
| `families` | list | モデルが日付入りの id である CLI について、設定に書く family ごとの `{"family", "resolves_to"}`。それ以外は `[]`。 |
| `fallback_updated` | string or null | adapter の予備の一覧を最後に確かめた日。adapter が先に例外を送出したときは `null`。 |
| `adapter_error` | string or null | adapter が送出した例外。正常に動いたときは `null`。 |
| `origin` | object or null | `{"kind", "path"}`。`kind` は `builtin` か `user`、`path` はユーザーモジュール。 |

<a id="reviewer-list"></a>

### `reviewer list`

List. コードのパネル（`--design` では design パネル）の席ごとに 1 つのエントリ、パネルの順。

| キー | 型 | 意味 |
| --- | --- | --- |
| `id` | string | 席の id。 |
| `provider` | string | その provider。 |
| `model` | object | 設定どおりのモデル。`family`、`version`、固定したときは `id`。 |
| `role` | string | そのロール。 |
| `origin` | string | どこに書かれたか。`config show` の `reviewer_origins` と同じ名前。 |

席は、設定にあるほかのキー（`when`、`high_risk_model`、`relevance`、`options`）もすべて持ちます。

<a id="doctor"></a>

### `doctor`

Object. `--strict` は `problems` が空でなければ 1 で終わります。

| キー | 型 | 意味 |
| --- | --- | --- |
| `platform` | object | `system`、`release`、`python`。Microsoft Store の Python では `store_python: true`。 |
| `providers` | object | provider 名をキーにし、その検出結果、`origin`、`read_only_enforcement`、`resume_support`、`live_check`、`adapter_error` など。[doctor](cli.md#doctor) を参照。 |
| `config` | object | `status`（`ok`、`invalid`、`error`）、有効なファイル（`global`、`project_override`）、`preset`、`problems`、`warnings`、`loosened`。 |
| `roles` | object | `orchestrator`、`architect`、`implementer`、`review_fixer` をキーにし、各席の provider、モデル、`status`（`ok`、`missing`、`unknown-provider`、`cli-missing`、`unresolvable-model`、`adapter-error`）。 |
| `reviewers` | list | コードのパネル。各席はロールと同じ形で、`id`、`role`、`origin`、当てはまるときは `when`、`condition`、`paths`、`high_risk_model`、`relevance`、`read_only`。 |
| `problems` | list of strings | おかしいところ。 |
| `notes` | list of strings | 知っておくとよいが、おかしくはないこと。`--strict` は数えません。 |
| `user_providers` | object | ユーザー adapter のディレクトリ。`directory`、`enabled`、`present`、`loaded`（`name`、`path`、`module`）、`errors`（`path`、`error`: 読み込みに失敗したファイル）、`problems`（`path`、`name`、`problem`: 読み込まれたが、改名していない `_resolve_latest` のように動かない部分のある adapter）。 |
| `antigravity` | object | `root`、`live`（このチェックアウトである導入先）、`autoload`（Antigravity がそこから読み込むもの）。 |
| `design_panel_source` | string | design パネルがどこから来るか。`fit`、`code`、`global`、`project`。 |
| `design_reviewers` | list | design パネル。`reviewers` と同じように診断します。コードのパネルから写した席は `id`、`role`、`origin` だけ。 |
| `language` | object | `reply`（タグか `null`）、`rewrite`、`layer`（`project`、`global`、`default`）、`check`（`script`、`words`、`latin`、`none`）、`hosts`（`claude` は `hooks status --json` が出すもの、`codex` と `agy` は `status: not-enforced`）。 |

設定を読めないときは診断を早めに終えます。`config` は `{"status": "error", "error", "global", "project_override"}` になり、`roles` と `reviewers` は空で、`design_panel_source`、`design_reviewers`、`language` は出ません。

<a id="hooks-status"></a>

### `hooks status`

Object. 状態にかかわらず終了コードは 0 です。

| キー | 型 | 意味 |
| --- | --- | --- |
| `settings_path` | string | 見た Claude Code の設定ファイル。 |
| `status` | string | `installed`、`stale`、`not-installed`、`unreadable`。 |
| `reasons` | list of strings | 古い理由。`python-differs`、`python-missing`、`relay-missing`、`relay-outdated`、`plugin-root-differs`（記録が別のチェックアウトを指す）、`record-differs`（記録がないか、別の設定ディレクトリや設定ファイルを指す）、`events-missing`（あるイベントにこちらのフックがないか 2 つ以上ある）、`entries-differ`（`install` が書く形の専用グループに入っていない。マッチャー・タイムアウト・引数が違う、または別のイベントにある）のどれか。 |
| `python` | string or null | エントリが実行するコマンド。 |
| `relay` | string | relay スクリプトのある場所、または置かれる場所。 |
| `plugin_root` | string or null | relay の記録が指すチェックアウト。 |
| `events` | list of strings | こちらのフックがあるイベント。 |
| `hooks_disabled` | boolean | 設定が `disableAllHooks` を設定しているかどうか。 |
| `error` | string or null | 設定ファイルを読めなかった理由。 |

<a id="runs-and-jobs"></a>

## 実行とジョブ

<a id="run"></a>

### `run`

Object. 実行のあとの結果で、キーとそれが入る条件は終わったジョブの記録と同じです。`--detach` のときは代わりに開始したジョブを出します（`jobs show` を参照）。`--print-command` のときはコマンド行を文章で出します。終了コードは `--json` がないときと同じです。

| キー | 型 | 意味 |
| --- | --- | --- |
| `stage` | string | 実行したロール。 |
| `status` | string | `succeeded` か `failed`。実行がどうだったか。 |
| `exit_code` | integer or null | CLI の終了コード。 |
| `stalled` | boolean | 出力がなくて止められたかどうか。 |
| `timed_out` | boolean | 全体の期限で止められたかどうか。 |
| `duration_seconds` | number | 実行にかかった時間。 |
| `model` | string or null | 解決したとおりの、実行したモデル。 |
| `session_id` | string or null | CLI が報告したときの、そのセッション id。 |
| `output` | string | Only: `--output` がないときだけ。モデルの答え（ジョブでは `.out` ファイルに残ります）。 |
| `answered` | boolean | `succeeded` で何か出力した実行だけ `true`。 |
| `error` | string | Only: 失敗して何か出力したときだけ。標準エラーの始めの部分。 |
| `resume` | object | Only: `--resume` のときだけ。`requested`、`mode`（`resumed` か `fresh`）、`resumed_from`、`reason`（[cli](cli.md#revising-the-plan-in-the-architects-own-session---resume) にある決まった文のどれか）、`outcome`、信頼して再開した実行では `trust: "newer"`。 |
| `warnings` | list of strings | Only: adapter に実行の警告があったときだけ。 |
| `suspended_seconds` | number | Only: 実行中にマシンがスリープしたときだけ。 |
| `output_written` | boolean | Only: `--output` への書き込みを断ったか、失敗したときだけ。`false`。 |
| `write_failed` | boolean | Only: `--output` への書き込みが失敗したときだけ（断ったときは入りません）。`true`。 |
| `output_target` | string | Only: `--output` への書き込みを断ったか、失敗したときだけ。そのまま残したファイル。 |
| `rejected_file` | string or null | Only: `--output` への書き込みを断ったか、失敗したときだけ。書くはずだったもの（実行が出したもの、判定役が走ったときは判定後の plan）を残した場所。何も残さなかったときは `null`。 |
| `units_judge` | object | Only: 分け方の判定役が plan を見たときだけ（`units_judge` ロールがある `run architect`。[workflow](workflow.md#design) を参照）。`status`、`used`、`outcome`、`plan_written`。意味は `status` の記録と同じ。 |

<a id="jobs-list"></a>

### `jobs list`

List. 記録されたジョブごとに 1 つのエントリ、新しい順。それぞれ、`jobs show` が `activity` なしで出すジョブの記録です。

| キー | 型 | 意味 |
| --- | --- | --- |
| `id` | string | ジョブ id。 |
| `stage` | string | 実行するロール。 |
| `status` | string | `starting`、`running`、`succeeded`、`failed`、`cancelled`、`abandoned`。 |
| `started_at` | string | 開始した時刻。 |
| `output_file` | string | 実行の答えを書く場所。 |

<a id="jobs-show"></a>

### `jobs show`

Object. ジョブの記録です。

| キー | 型 | 意味 |
| --- | --- | --- |
| `id` | string | ジョブ id。 |
| `stage` | string | 実行するロール。 |
| `status` | string | `jobs list` と同じ。 |
| `started_at` | string | 開始した時刻。 |
| `output_file` | string | 実行の答えを書く場所。 |
| `activity` | object | Only: ジョブに activity のファイルができてからだけ。`count`、`context_tokens`、`elapsed_seconds`、`lines`（`n`、`s`、`line`）、`dropped`、`omitted`、`quiet_seconds`（新しいツール行が出ていない秒数。ジョブが終わった後は `null`）、`may_be_stuck`（`quiet_seconds` が `progress.quiet_notice_seconds` に達したか。`0` で止まります）。[jobs](cli.md#jobs) を参照。 |

記録には、ジョブが進むにつれて書いたもの（`command`、`timeout_seconds`、`prompt_file`、`force`、`pid`、`claimed_at`、`finished_at`）と、終わったあとは `run --json` が持つ結果のキー（`output` と `answered` を除く）も入ります。作業単位のジョブには `unit` と `worktree`（作業単位がその場で走るときは `null`）も入ります。判定役が見た `run architect` のジョブには、`run --json` と同じく結果のキー（その `detail`）として `units_judge` が入ります。`--output` への書き込みを断ったか失敗したジョブには `output_written: false`、`output_target`、`rejected_file` が入り、失敗したときは `write_failed: true` も入ります。

<a id="jobs-wait"></a>

### `jobs wait`

Object. ジョブが終わるか待ちが終わったときの、`jobs show` が出すとおりのジョブの記録です。

| キー | 型 | 意味 |
| --- | --- | --- |
| `id` | string | ジョブ id。 |
| `stage` | string | 実行するロール。 |
| `status` | string | `jobs list` と同じ。 |
| `started_at` | string | 開始した時刻。 |
| `output_file` | string | 実行の答えを書く場所。 |
| `waited_out` | boolean | Only: ジョブがまだ動いているうちに待ちが終わったときだけ。`true`（終了コード 4）。 |
| `activity` | object | Only: ジョブに activity のファイルができてからだけ。`jobs show` と同じ。 |

ジョブ id を複数渡したときは、代わりにキー `jobs` を 1 つだけ持つオブジェクトになります。値はそれらの記録（それぞれ上と同じ）を渡した順に並べたリストです。

<a id="units-status"></a>

### `units status`

Object. plan の作業単位です。

| キー | 型 | 意味 |
| --- | --- | --- |
| `plan_sha256` | string | plan の sha256。plan がなければ `""`。 |
| `units` | list | 作業単位ごとに 1 つ、plan の順に。`name`、`kind`、`status`（`pending`、`running`、`succeeded`、`failed`、`cancelled`、`conflicted`、`merged`）、`job`、`base_commit`、`in_place`、`worktree`。 |
| `ready` | list of strings | いま始められる作業単位。`pending` で、依存がすべてマージ済みのもの。 |
| `failed` | boolean | どれかの作業単位が失敗し、それとともに実装のステージが失敗したか。 |
| `unit_tests` | string | `implementation.unit_tests`。`worktree` か `after_merge`。 |
| `units_judge` | object or null | 分け方の判定役の最新の記録と `for_current_plan`。`status` の `units_judge` と同じ。記録がないときは `null`。 |

`.ai/execution/units.json` の作業単位の記録には `copies_skipped` が入ることもあります。
worktree に入らなかった `implementation.worktree_files` のエントリごと、および CLI 自身がコピーするファイル
（プロバイダのファイル、プロジェクトファイル、計画、決定事項）のうちリンクやファイルでないものとして飛ばしたものごとに
`{"path", "reason"}` を 1 つ持ち、そういうものがあるときだけ入ります。

<a id="units-merge"></a>

### `units merge`

Object. マージがどうなったかです。競合したマージも、終了コード 7 で終わりつつこれを出します。

| キー | 型 | 意味 |
| --- | --- | --- |
| `unit` | string | 作業単位。 |
| `status` | string | `merged` または `conflicted`。 |
| `files` | integer | Only: きれいにマージできたときだけ。マージしたファイルの数。 |
| `conflicts` | list of strings | Only: 競合したときだけ。解決すべきファイル。 |
| `brief` | string | Only: 競合したときだけ。競合の指示書。プロジェクトからの相対パス。 |
| `outside_files` | list of strings | Only: マージを行ったときだけ。作業単位が自分の `files` の外で変えたファイル。 |
| `resolved_files` | list of strings | Only: `--resolved` のときだけ。競合を解決したファイル。 |

<a id="reviews"></a>

## レビュー

<a id="review-snapshot"></a>

### `review snapshot`

Object. `reviews/review-target.json` が持つスナップショットのメタデータと、サイズの上限についての 3 つのキーです。

| キー | 型 | 意味 |
| --- | --- | --- |
| `generated_at` | string | 取った時刻。 |
| `round_id` | string | スナップショットごとに新しい id。 |
| `strategy` | string | diff の取り方。`git diff HEAD` など。 |
| `base` | string or null | 渡した `--base`。なければ `null`。 |
| `head` | string | `HEAD` があったコミット。 |
| `base_commit` | string | diff を取った基準のコミット。 |
| `tree` | string | git の tree オブジェクトとしての作業ツリー。 |
| `incremental_from` | string | このラウンドが修正だけに絞る元のラウンドの tree。全体のスナップショットでは `""`。 |
| `full_diff` | string | 差分だけのラウンドでの変更全体の diff。それ以外は `""`。 |
| `scope` | string | ラウンドが修正に絞り込むなら `fix`、それ以外は `whole`。 |
| `recheck` | boolean | `review.whole_change_recheck` のためにこのスナップショットが変更全体を取ったかどうか。 |
| `tested_tree` | string | Only: `review.start_before_tests` がオンのときだけ。作業ツリーを git の tree オブジェクトにしたもので、`review.incremental_rounds` によらず残します。ラウンドのテストが通らなければならないツリーです。 |
| `files` | list of strings | レビュアーに見せるファイル。 |
| `changed_paths` | list of strings | 変更が触れるすべてのパス。送らないファイルと改名元も含みます。 |
| `condition_paths` | list of strings | パスで絞り込むレビュアーを照らし合わせるパス。 |
| `untracked_included` | list of strings | diff に入れた未追跡のファイル。 |
| `withheld` | list | diff に入れなかったファイル。それぞれ `path` と、一致した `pattern` か読まなかった `reason`。 |
| `exclude_patterns` | list of strings | 有効な `review.exclude` のパターン。 |
| `bytes` | integer | diff のバイト数。 |
| `lines_added` | integer | 追加した行数。 |
| `lines_deleted` | integer | 削除した行数。 |
| `sha256` | string | diff の sha256。 |
| `empty` | boolean | 何も変わっていないかどうか（終了コード 1）。 |
| `change_chars` | integer | `review.context.max_chars` が測る大きさ。 |
| `max_chars` | integer | `review.context.max_chars`。 |
| `over_context` | boolean | `change_chars` がそれを超えているかどうか。 |
| `surrounding` | object | Only: 囲んでいるシンボルを凍結したときだけ。凍結したものと、取り出さなかったもの。 |
| `instruction_changes` | list of strings | 中身が `base_commit` と異なる project ファイルと指示のファイル。追跡されていないものも含みます。ひとつでもあればそのラウンドは高リスクになります。 |

<a id="review-run"></a>

### `review run`

Object.

| キー | 型 | 意味 |
| --- | --- | --- |
| `ok` | integer | `ok` で戻ったレビュアーの数。 |
| `failed` | integer | 失敗したレビュアーの数。 |
| `partial` | integer | 変更をファイルで渡されたレビュアーの数。 |
| `reviewers` | list | 実行したレビュアーごとに 1 つのエントリ。`id`、`provider`、`role`、`model`、`status`（`ok`、`partial`、`failed`、`stalled`、`unparsed`）、`error`、`duration_seconds`、`findings`、`report`、`delivery`（`inline` か `file`）、`change_chars`、`inline_chars`、`snapshot`、`over_budget`、`budget_chars`、`usage`、当てはまるときは `model_slot`、`warnings`。 |
| `counts` | object | まとめたレポートの数。`review show` と同じ。 |
| `optimization` | object | ラウンドが決めたこと。コード: `requested_level`、`level`（`aggressive`、`balanced`、`quality`）、`escalated`、`high_risk`、`gate`（`allow`、`warn`、`refuse`）、`test_status`、`max_findings`、`reviewer_limit`、`files`、`lines`、`conditional`、`declared`、`alongside_tests`（`test_status` がスナップショット自身のツリーで記録された結果かどうか。`review.start_before_tests`）。`--design`: `level`、`high_risk`、`declared`、`conditional`、`files`。 |
| `plan` | string | Only: `--design` のときだけ。レビューした plan。 |
| `surrounding` | object | Only: `review.context.surrounding: enclosing` が有効なコードのラウンドだけ。取り入れた文脈と外した文脈。 |
| `measurement` | object | Only: `--surrounding` のときだけ。`surrounding`、`snapshot`、`tree`、`head`、`base`、`workflow`、`epoch`、`rerun`、`inputs`。 |

断られたラウンド（終了コード 3）は標準出力に何も出しません。

<a id="review-consolidate"></a>

### `review consolidate`

Object. `consolidated.json` が持つとおりの、まとめたレポートです。

| キー | 型 | 意味 |
| --- | --- | --- |
| `generated_at` | string | 作った時刻。 |
| `iteration` | integer | ラウンド。 |
| `lineage` | string | ラウンドを数える単位のワークフロー、ブランチ、基準。 |
| `snapshot` | object | レビューしたもの。`sha256`、`files`、`round_id`、`over_budget`、`budget_chars`、そしてスナップショットが記録していれば `scope` と `recheck`。 |
| `coverage` | object | `round` と `change`（それぞれ `complete`、`unverified`、`none`）、`unverified_since`、`change_chars`、`inline_chars`。[カバレッジ](reviews.md#coverage) を参照。 |
| `reviewers` | list | 各レビュアーのエントリ。`review run` と同じ。 |
| `counts` | object | `findings_total`、`by_severity`、`duplicates_merged`、`duplicate_candidates`、`reviewers_total`、`reviewers_ok`、`reviewers_partial`、`reviewers_failed`、そしてその 4 つに `snapshot_` を付けたもの。`pre_existing` にある指摘は数えません。 |
| `duplicate_candidates` | list | 同じかもしれない指摘の組。 |
| `findings` | list | 指摘ごとに 1 つのエントリ。`id`、`key`、`severity`（`critical`、`high`、`medium`、`low`）、`file`、`line`、`category`、`problem`、`impact`、`evidence`、`recommended_fix`、`reported_by`、`duplicate_count`、`triage`（`needs-triage`、`accepted`、`rejected`、`duplicate`、`needs-investigation`）、`triage_note`、トリアージしたあとは `triage_set_at`。まとめられた指摘には `merged_reports` があり、報告ごとの `reviewer`、`severity`、`category`、`line` と本文の項目を持ちます。中・低の既存の問題の指摘はここになく、`pre_existing` にあります。既存の問題ではない報告とまとめられたもの、重大度が critical・high または `review.blocking_severities` にあるもの、前のラウンドの `rejected` 以外のトリアージを引き継ぐもの、そして設計ラウンドの指摘はすべて、`category` を付けてここにあります。 |
| `pre_existing` | list | コードのラウンドで、まとめられた報告がどれも `Category: pre-existing` である中・低の指摘（上で `findings` に残るものを除く）。`findings` と同じ形で、トリアージの項目はありません。ID は `P1..`。このバージョンより前に書かれたレポートにはありません。[トリアージ](reviews.md#triage) を参照。 |
| `surrounding` | object | Only: ラウンドが周りの文脈を運んだときだけ。 |
| `measurement` | object | Only: `review run --surrounding` のあとだけ。`triage_at_build` を含みます。 |

<a id="review-show"></a>

### `review show`

Object. `review consolidate` と同じ、まとめたレポートです。`--accepted` のときは、`findings` は受け入れたものだけです。指摘の id を渡したとき（`review show F3 F5`）は、その指摘だけです。`--brief` のときは、代わりに独自の小さなオブジェクトになります。`iteration`、`counts`、`duplicate_candidates`、`findings`（指摘ごとに 1 つ。`id`、`severity`、`category`、`file`、`line`、`reported_by`、`triage`、`problem`、`possible_duplicates`）、`pre_existing_count` です。

| キー | 型 | 意味 |
| --- | --- | --- |
| `generated_at` | string | 作った時刻。 |
| `iteration` | integer | ラウンド。 |
| `lineage` | string | ラウンドを数える単位のワークフロー、ブランチ、基準。 |
| `snapshot` | object | `review consolidate` と同じ。 |
| `coverage` | object | `review consolidate` と同じ。 |
| `reviewers` | list | `review consolidate` と同じ。 |
| `counts` | object | `review consolidate` と同じ。 |
| `duplicate_candidates` | list | `review consolidate` と同じ。`--brief` のときや指摘の id を渡したときは、両方の指摘が `findings` にある組だけです。 |
| `findings` | list | `review consolidate` と同じ。`--brief` のときは上の短い項目です。 |
| `pre_existing` | list | `review consolidate` と同じ。`--accepted` や指摘の id を渡してもそのままです。 |
| `pre_existing_count` | integer | Only: `--brief` のときだけ。既存の指摘の数で、`pre_existing` の代わりです。 |
| `surrounding` | object | Only: ラウンドが周りの文脈を運んだときだけ。 |
| `measurement` | object | Only: `review run --surrounding` のあとだけ。 |

<a id="review-status"></a>

### `review status`

Object. `--design` のときは、下に挙げたコードのキーの代わりに最後の手当てが `final_revision` になり、`max_review_iterations` はありません。

| キー | 型 | 意味 |
| --- | --- | --- |
| `iteration` | integer | ラウンド。 |
| `max_iterations` | integer | ラウンドの予算。`review.code.max_iterations`、`--design` では `review.design.max_iterations`。 |
| `max_review_iterations` | integer | `--design` なしのときだけ。`max_iterations` と同じ値を、設定の名前が変わる前のキーで。 |
| `blocking` | list of strings | 解決していないブロッキングの指摘の id。 |
| `blocking_count` | integer | その数。 |
| `wanted` | list of strings | ループを続けさせている解決していない指摘の id。`re_review_recommended`、`iteration_budget_exhausted` と最後のパスはこれについてのもの。`blocking` と同じで、`review.whole_change_recheck` が on なら Low より上のものすべて。 |
| `accepted_count` | integer | 受け入れた指摘の数。 |
| `re_review_recommended` | boolean | もう 1 ラウンドが必要で、予算の内かどうか。`review.whole_change_recheck` が on ならそのループによる。 |
| `iteration_budget_exhausted` | boolean | ラウンドの予算を使い切ったかどうか。きれいな変更全体のラウンドで終わったレビュー（`review.whole_change_recheck`）では false。 |
| `coverage` | object or null | `review consolidate` と同じ。持たないレポートでは `null`。 |
| `reviewers_partial` | integer | このスナップショットのレビュアーのうち、変更をファイルで渡された数。 |
| `over_budget` | boolean | `--force` が `review.context.max_chars` を超えさせたから走ったラウンドかどうか。 |
| `counts` | object | `review consolidate` と同じ。 |
| `final_fix` | string or null | 予算を使い切ったあと、または `review.whole_change_recheck` のレビューが受け入れた指摘を残して終わったあとの、最後のラウンドの修正の状態。`pending`、`retest`、`done`、`blocked`、`unaccepted`。それまでは `null`。`--design` では `final_revision` で、`pending`、`done`、`blocked`、`approved`、`implemented`、`unaccepted`。 |
| `final_fix_pending` | boolean | その手当てがまだ残っているかどうか。`--design` では `final_revision_pending`。 |
| `whole_change_recheck` | boolean | `--design` なしのときだけ。`review.whole_change_recheck`。 |
| `round_scope` | string または null | `--design` なしのときだけ。報告されたラウンドがレビューしたもの、`fix` または `whole`。レポートが無ければ `null`。 |
| `next_review` | string または null | `--design` なしのときだけ。次に行うラウンド、`fix` または `whole` で、`review snapshot` が取るとおりのもの（`fix` は指摘が受け入れられているときだけ）。無ければ `null` で、`review.whole_change_recheck` が off なら常に `null`。 |
| `surrounding` | object | Only: ラウンドが周りの文脈を運んだときだけ。 |
| `round_tests` | object | Only: `--design` なしで、`review.start_before_tests` がオンで、レポートがあるときだけ。`state` -- `usable`、`pending`、`failed`、`changed` または `unchecked` -- と、文の `detail`。レポートが持つラウンドについてのものです。指摘の受け入れと fix brief は `usable`（または `unchecked`）を待ちます。`failed` か `changed` ならラウンドは使わないので、ラウンドが残っている限り、指摘がどうであれ `re_review_recommended` は true で、`review.whole_change_recheck` がオンなら `next_review` は `whole` です（`status` の `review` でも同じ）。`pending` はどちらも指摘が決めたままにします。`unchecked` はオプションがオフで取ったレポートだけです。 |
| `enabled` | boolean | Only: `--design` のときだけ。この工程を実行するかどうか。 |
| `mode` | string | Only: `--design` のときだけ。`on`、`off`、`auto`。 |
| `reason` | string or null | Only: `--design` のときだけ。`auto` がそう決めた理由。`on` と `off` では `null`。 |
| `reviewers` | list of strings | Only: `--design` のときだけ。design パネルの id。 |
| `panel_source` | string | Only: `--design` のときだけ。`fit`、`code`、`global`、`project`。 |
| `optimization` | object | Only: `--design` のときだけ。次の design ラウンドが決めること。 |

<a id="design-approve"></a>

### `design approve`

Object. `state.json` が `design_approval` に持つとおりの承認です。

| キー | 型 | 意味 |
| --- | --- | --- |
| `sha256` | string | plan の sha256。 |
| `plan` | string | リポジトリからの相対パスの plan。 |
| `approved_at` | string | 承認した時刻。 |
| `open_findings` | list of strings | まだ開いている design の指摘の id。 |
| `open_findings_of_current_plan` | boolean or null | それがこの plan の文面のレビューから来たものかどうか。開いているものがなければ `null`。 |
| `design_round` | string or null | 承認の対象になった design のラウンド。なければ `null`。 |
| `decisions_sha256` | string or null | その時点の design の質問への回答の sha256。質問をしていなければ `null`。 |
| `already_approved` | boolean | この plan がこのラウンドとこれらの回答に対してすでに承認されていて、何も記録しなかったかどうか。 |
| `workflow` | string | ワークフロー。 |

<a id="design-questions-show"></a>

### `design questions show`

Object. plan を書く前にした質問で、`state.json` が `design_questions` に持つとおりのものです。
[Design の質問](workflow.md#design-questions) を参照してください。

| キー | 型 | 意味 |
| --- | --- | --- |
| `mode` | string | `design.ask_questions` から決まる `off`、`auto`、`on`、`grill`。 |
| `state` | string | `off`、`none`、`open`、`round-required`、`answered`。 |
| `pending` | boolean | 未回答の質問がある間だけ `true`。 |
| `questions` | list | 質問ごと、古い順（`--open` では未回答のものだけ）。`id`、`round`、`by`（`orchestrator` か `architect`）、`topic`、`question`、`why`、`options`（`key`、`text`）、`recommended`（`key`、`reason`。または `null`）、`asked_at`、`answer`（`kind`（`option`、`text`、`delegated`）、`text`、`answered_at`。未回答の間は `null`）、`history`（以前の回答。それぞれ `revised_at` 付き）。 |
| `rounds` | list | architect のラウンドごと。`round`、`by`、`recorded_at`、`count`。 |
| `decisions_file` | string or null | リポジトリからの相対パスの `decisions.md`。何か記録されるまでは `null`。 |
| `workflow` | string | ワークフロー。 |

<a id="workflow-state"></a>

## ワークフローの状態

<a id="status"></a>

### `status`

Object.

| キー | 型 | 意味 |
| --- | --- | --- |
| `verdict` | string | `continue` か `stop-and-report`。 |
| `reasons` | list of strings | `stop-and-report` である理由。 |
| `stalls` | list | 止まっているか死んでいるように見える実行中の工程。`token`、`stage`、`started_at`、`elapsed_seconds`、`deadline_seconds`、`pid`、`process_alive`、`reason`。 |
| `abandoned_stages` | list of strings | この呼び出しが死んでいると見て `abandoned` にした工程。 |
| `in_flight` | object | いま動いているもの。トークンをキーにします。 |
| `review` | object | `iteration`、`max_iterations`、`max_review_iterations`（同じ値）、`blocking`、`wanted`、`accepted`、`refused_for_size`、`identical_rounds`、`final_fix`、`final_fix_pending`、`next_review`、`round_tests`（値は `review status` と同じ。`round_tests` はそちらで省かれるときは `null`）、`start_before_tests`（常に入る bool。`review.start_before_tests` がオンか）。 |
| `design_review` | object | `enabled`、`mode`、`reason`、`iteration`、`max_iterations`、`blocking`、`wanted`、`accepted`、`refused_for_size`、`identical_rounds`、`final_revision`、`final_revision_pending`、`optimization`（値は `review status --design` と同じ）。 |
| `design_approval` | object | `required`、`state`（`pending`、`stale`、`approved`、`no-plan`、`not-required`、`implemented-unapproved`）、`pending`、`stale_reason`（`plan-changed`、`reviewed-since`、`decisions-changed`、`null`）など。[承認](workflow.md#approval) を参照。 |
| `design_questions` | object | `mode`（`off`、`auto`、`on`、`grill`）、`state`（`off`、`none`、`open`、`round-required`、`answered`）、`pending`、`open`、`answered`、`total`、`architect_rounds`、`max_rounds`、`decisions_file`。[Design の質問](workflow.md#design-questions) を参照。 |
| `progress` | object | `updates`（`on`、`off`、`auto` のいずれか）、`interval_seconds`、`quiet_notice_seconds`、`wait_seconds`（`jobs wait` の既定の待ち時間。null は解決済み）。[進み具合の報告](workflow.md#progress-reports) を参照。 |
| `instructions` | object | `in_force`: 指示のソースごとに 1 つのエントリで、`role`（ロール。席なら `reviewers.<id>` か `design_reviewers.<id>`）、`layer`（`global` か `project`。席はそのパネルが来た層）、`kind`（`inline` か `file`）、`path`（相対パス。`inline` なら `""`）、`chars`、`problem`（ファイルから何も得られなかった理由。読めたら `""`）。`orchestrator`: orchestrator の本文をつないだもの。なければ `""`。[常設の指示](configuration.md#standing-instructions-instructions) を参照。 |
| `implementation` | object | `unit_tests`（`worktree` か `after_merge`）。 |
| `units_judge` | object or null | 分け方の判定役の最新の記録（`state.json` の `units_judge` にあるとおり。`state show` を参照）に `for_current_plan` を加えたもの。`for_current_plan` は、その `plan_sha256`（実行が書いたときの plan）が今の plan の sha256 と同じかどうかで、手で編集したあとや `units join` のあとは `false`。記録がないとき（`units_judge` ロールがないときも）は `null`。 |
| `budgets` | object | 工程ごとの `used`、`limit`、`remaining`。 |
| `total_delegated_runs` | object | `used` と `limit`。 |
| `runtime_remaining_seconds` | integer or null | 委任した実行時間の残り（切り上げ）。上限がなければ `null`。 |
| `runtime` | object | `used`、`limit`、`remaining`、`suspended`。 |
| `tokens` | object | `tokens show --json` が出すもの。 |
| `optimization` | object | 次の `review run` が決めること。`review run` と同じ。修正だけの再レビューのラウンドでは、`conditional` に `when: re-review` の記録が入ります。[ラウンドが必要としないロール](reviews.md#roles-a-round-does-not-need) を参照。 |
| `tiers` | object | `implementer` と `review_fixer`: その工程の直前の実行が記録した `tier_choice` -- `tier`（ティア名。role 本来のモデルなら `null`）、`source`（`auto`、`explicit`、`off`）、`reason`（表示用）、`cause`（`light`、`retry`、`size`、`risk`、`doubt`、`caller`。数えるときはこちら） -- 。その実行が記録しなかったときは（`light` tier も `--tier` もない、または `optimization.auto_tier: false`）`null`。 |
| `acceptance` | object or null | 受け入れが記録されていなければ `null`。記録されていれば（`workflow accept`）記録 -- `tree`、`head`、`accepted_at`、`note`、`reviewed`、`tested`。[`workflow accept`](#workflow-accept) と同じ -- に、`matches_working_tree`（`true`、`false`、git が比べられないかサブモジュールの中に編集があれば `null`）と `changed_since`（そのあと変わったファイル。このワークフローのフォルダ（`<workspace.dir>/workflows/<id>`）の下のものは除きます。一致すれば `[]`、比べられなければ `null`）に加え、`dirty_submodules`（中に未コミットまたは未追跡の変更があるサブモジュール。なければ `[]`、git が調べられなければ `null`）を加えたもの。サブモジュールの中の編集はどの tree にも入らないので、そのとき一致は不明（`null`）になります。差があると確かなときは `false` のままです。 |
| `workflow` | string | ワークフロー。 |
| `also_active` | list of strings | この作業ツリーで動いているように見えるほかのワークフロー。 |

<a id="state-show"></a>

### `state show`

Object. `state.json` そのままです。

| キー | 型 | 意味 |
| --- | --- | --- |
| `version` | integer | `1`。 |
| `runs` | list | ファイルの形式のために残しているもので、何も書き込みません。 |
| `ledger` | object | 予算の台帳。`epoch`、`started_at`、`attempts`、`in_flight`、`signatures`、`total_delegated_runs`、`runtime_seconds`、`tokens` など。 |
| `updated_at` | string | ファイルを最後に書いた時刻。 |
| `events` | list | 記録された工程のイベントすべて、古い順。`stage`、`status`、`at`、そして工程がほかに記録したもの。作業単位の implementer の終了イベントには `unit` と `in_place`（worktree ではなく手元のツリーで走ったかどうか。このキーができる前のイベントにはありません）が入ります。 |
| `design_approval` | object | Only: plan を承認したあとだけ。`design approve --json` が出すものから `already_approved` と `workflow` を除いたもの。 |
| `design_questions` | object | Only: design の質問かラウンドを記録したあとだけ。`design questions show --json` が出すとおりの `questions` と `rounds`。 |
| `units_judge` | list | Only: 分け方の判定役が走ったあとだけ。その記録で、古い順、最後の 20 件を残します。各記録は `status`（`ok`、`unparsed`、`invalid`、`failed`、`timed_out`、`stalled`、`budget_spent`、`refused`）、`attempted`、`answer`（`single`、`units`、`null`）、`proposed`（提案された作業単位の `name`、`kind`、`files`、`depends_on`、`steps`、または `null`）、`reason`、`architect`（`split`（`single`、`units`、`unreadable`）、`units`、`error`）、`used`（書かれた plan が答えを反映しているか）、`outcome`（`applied`、`same`、`kept`、`not_applied`、`not_written`）、`restored`、`plan_written`、`units_span_sha256`、`problems`、`plan_sha256_before`、`plan_sha256`、`resumed`、`provider`、`model`、`usage`、`duration`、`warnings`、`at` を持ちます。自由記述は伏せ字にして長さを切り、判定役の生の答えは残しません。これは run log のイベントではありません。実行そのものの `units_judge` イベントは台帳が書くものです。 |

<a id="budget-show"></a>

### `budget show`

Object.

| キー | 型 | 意味 |
| --- | --- | --- |
| `started_at` | string | 予算が始まった時刻。 |
| `budgets` | object | 工程ごとの `used`、`limit`、`remaining`。 |
| `total_delegated_runs` | object | `used` と `limit`。 |
| `runtime_remaining_seconds` | integer or null | 委任した実行時間の残り（切り上げ）。上限がなければ `null`。 |
| `runtime` | object | `used`、`limit`、`remaining`、`suspended`。 |
| `signatures` | object | 工程ごとに、同じ結果を続けて出した回数。 |
| `in_flight` | object | いま動いているもの。トークンをキーにします。 |
| `stalls` | list | `status` と同じ。 |
| `tokens` | object | `tokens show --json` が出すもの。 |
| `passes` | object | 作業単位が試行を分け合っている工程ごとに、`key`（その pass の plan のハッシュ）と `pieces`（そこで走った作業単位）。 |

<a id="tokens-show"></a>

### `tokens show`

Object.

| キー | 型 | 意味 |
| --- | --- | --- |
| `by_stage` | object | 工程ごとの集計。 |
| `by_label` | object | ラベルごとの集計。レビュアーの id、`architect:resumed`、tier のラベル。 |
| `totals` | object | 合計。`runs`、`measured_runs`、`priced_runs`、`tool_reported_runs`、`input_tokens`、`output_tokens`、`total_tokens`、`cache_read_tokens`、`cache_write_tokens`、`billed_tokens`、`cost_usd`、`prompt_chars`、`tool_uses`、`tool_output_chars`、`tool_uses_by_name`。 |
| `complete` | boolean | すべての実行がトークンを報告したかどうか。`false` なら合計は下限です。 |
| `priced` | boolean | すべての実行が費用を報告したかどうか。 |

<a id="optimization-report"></a>

### `optimization report`

Object. `by_context` から下のキーは [optimization](cli.md#optimization) で説明しています。

| キー | 型 | 意味 |
| --- | --- | --- |
| `rounds` | integer | 記録されたコードレビューのラウンド。 |
| `ran` | integer | そのうち走ったもの。 |
| `refused` | integer | そのうち断られたもの。 |
| `refused_by` | object | 断ったものごとの数。`gate`、`context`。 |
| `levels` | object | 有効だったレベルごとのラウンド数。 |
| `gates` | object | ゲートの判定ごとのラウンド数。`allow`、`warn`、`refuse`。 |
| `escalated` | integer | 高リスクのパスで引き上げたラウンド。 |
| `escalation_patterns` | object | パターンごとの引き上げの数。 |
| `always_escalated` | boolean | すべてのラウンドを引き上げたかどうか。 |
| `panel_reduced` | integer | パネルを減らしたラウンド。 |
| `conditional` | object | `added`、`left_out`、`declared_rounds`。 |
| `relevance` | object | コードのラウンドに出番のなかったロール。`judged`、`added`、`left_out`、`left_out_by_level`、`estimated_saving`。 |
| `design_relevance` | object | design のラウンドについての同じもの。 |
| `re_review` | object | 修正だけの再レビューのラウンドが外した席と、開いた指摘のために残した席（`when: re-review` の記録）。キーは `relevance` と同じで、`relevance` とも `conditional` とも別に数えます。 |
| `tiers` | object | `implementer` と `review_fixer` について、`tier_choice` を記録した実行のイベントから: `runs`、`by_source`（`auto`、`explicit`、`off`）、`by_tier`（ティア名。role 本来のモデルは `own_model`）、`light_failed`（`light` で走り、`ok` で終わらなかったか応答しなかった実行。モデルを解決できなかった実行も含む）、`retried_on_role_model`（light の実行が失敗した後、CLI が role 本来のモデルに回した実行。実行イベントの `tier_choice.cause` -- `light`、`retry`、`size`、`risk`、`doubt`、`caller` -- で数え、表示用の `reason` では数えない）。 |
| `rounds_without_a_test_result` | integer | ゲートのためのテスト結果が記録されていないラウンド。 |
| `reviewer_runs` | integer | コードレビューのレビュアーの実行。 |
| `measured_runs` | integer | そのうち使用量を報告したもの。 |
| `billed_tokens` | integer | それらの課金トークン。 |
| `billed_per_round` | number or null | 走ったラウンドあたり。 |
| `estimated_saving` | number | 断ったラウンドについての見積もり。 |
| `design_rounds` | integer | 走った design のラウンド。 |
| `design_refused` | integer | 断った design のラウンド。 |
| `design_reviewer_runs` | integer | design のレビュアーの実行。 |
| `design_measured_runs` | integer | そのうち使用量を報告したもの。 |
| `design_billed_tokens` | integer | それらの課金トークン。 |
| `design_billed_per_round` | number or null | 走った design のラウンドあたり。 |
| `tool_reported_runs` | integer | ツールの使用を報告したコードの実行。 |
| `tool_output_reported_runs` | integer | ツールの出力を報告したコードの実行。 |
| `tool_uses` | integer | それらのツール呼び出し。 |
| `tool_output_chars` | integer | それらの観測したツールの出力。 |
| `tool_uses_per_run` | number or null | 報告した実行あたり。 |
| `tool_output_chars_per_run` | number or null | 出力を報告した実行あたり。 |
| `design_tool_reported_runs` | integer | design の実行についての `tool_reported_runs`。 |
| `design_tool_output_reported_runs` | integer | design の実行についての `tool_output_reported_runs`。 |
| `design_tool_uses` | integer | design の実行についての `tool_uses`。 |
| `design_tool_output_chars` | integer | design の実行についての `tool_output_chars`。 |
| `design_tool_uses_per_run` | number or null | design の実行についての `tool_uses_per_run`。 |
| `design_tool_output_chars_per_run` | number or null | design の実行についての `tool_output_chars_per_run`。 |
| `by_context` | object | 周りの文脈の `with` と `without` に分けたコードのラウンド。 |
| `paired` | object | 1 つのスナップショットを文脈ありとなしで実行した組。`pairs`、`pairs_total`、`pairs_listed`、`with`、`without`、`delta`、`note`。 |
| `scorecard` | object | `code`、`design`、`total`。各レビュアーが報告したもの、決めたこと、かかった費用。 |
| `architect_revisions` | object | `attempts`、`resumed`、`fresh`、`fallbacks`。 |
| `units` | object | Only: 作業単位か分け方の判定役が何かを記録に残したときだけ。implementer の実行があるワークフローのうち分けられた plan、並行・その場・`unknown`（`in_place` ができる前のイベント）の作業単位の実行、マージの衝突、そして分け方の判定役の記録の状態・答え・結果・`used`・`restored` ごとの数、architect から判定役への移り変わり、その使用量。 |

<a id="progress-record"></a>

### `progress record`

Object.

| キー | 型 | 意味 |
| --- | --- | --- |
| `stage` | string | 記録した工程。 |
| `repeats` | integer | このシグネチャを続けて出した回数。 |
| `stop` | boolean | それが上限に達して、ループを止めるべきかどうか。 |

<a id="workflow-list"></a>

### `workflow list`

Object.

| キー | 型 | 意味 |
| --- | --- | --- |
| `current` | string | このコマンドが解決したワークフロー。 |
| `workflows` | list | ここにあるすべてのワークフロー、最近動いた順。`workflow`、`dir`、`started_at`、`updated_at`、`last_activity_monotonic`、`last_stage`、`last_status`、`in_flight`（工程のリスト）、`runs`。 |

<a id="workflow-show"></a>

### `workflow show`

Object.

| キー | 型 | 意味 |
| --- | --- | --- |
| `workflow` | string | ワークフローの id。 |
| `origin` | string | どの決まりで選んだか。`requested`（`--workflow`）、`environment`（`DEV_ORCHESTRA_WORKFLOW`）、`session`（ホストのセッション id）、`pointer`（`current.json`）、`new`。 |
| `dir` | string | その成果物のディレクトリ。 |
| `container` | string | `.ai/` のディレクトリ。 |
| `root` | string | リポジトリのルート。 |
| `also_active` | list of strings | この作業ツリーで動いているように見えるほかのワークフロー。 |

<a id="workflow-accept"></a>

### `workflow accept`

Object. `state.json` が `workflow_acceptance` に持つ受け入れに、ワークフローと置き換えたものを
加えたもの。`reviewed` と `tested` は関係を表します。`state` -- `same`（tree が同じ）、
`orchestrator-only`（違うのはワークスペースとプロジェクトの設定ファイルだけ）、`changed`（ほかの
ファイルが違う）、`unknown`（比べる tree がない、または git が失敗した） --、`tree`（比べた tree、
または `null`）、`files`（オーケストレーター／設定ファイル以外の違うファイル）、`orchestrator_files`
（そのファイル）です。`unknown` のときは 2 つの一覧とも `null` です。パスはエスケープし（制御文字は
`\xNN`）、すべて並べます。

| キー | 型 | 意味 |
| --- | --- | --- |
| `tree` | string | 受け入れた作業ツリーの git tree id。 |
| `head` | string or null | 受け入れたときの HEAD。コミットがなければ `null`。 |
| `accepted_at` | string | 受け入れた時刻。 |
| `note` | string or null | `--note` で渡したユーザーの言葉。秘匿情報は伏せます。なければ `null`。 |
| `reviewed` | object | 最後にレビューした snapshot（`review-target.json` の `tree`、なければ `tested_tree`）との関係。 |
| `tested` | object | いちばん新しいテスト結果の tree との関係。その結果が tree を持たなければ `unknown` で、`review.start_before_tests` がオフのときがそうです。 |
| `replaced` | object or null | この受け入れが置き換えたもの。`tree` と `accepted_at`。最初の受け入れなら `null`。 |
| `workflow` | string | ワークフロー。 |

<a id="workflow-check-accepted"></a>

### `workflow check-accepted`

Object. 受け入れが記録されていなければ何も出しません（exit 8）。

| キー | 型 | 意味 |
| --- | --- | --- |
| `matches` | boolean | `<rev>` の tree id が受け入れたものとちょうど同じか、違いがこのワークフローのフォルダ（`<workspace.dir>/workflows/<id>`）の下だけか（exit 0。違えば exit 1）。プロジェクトの設定ファイルと、ワークスペースのそのほかのファイルの違いは、違いとして数えます。 |
| `rev` | string | 渡したリビジョン。 |
| `rev_tree` | string | その tree id。 |
| `accepted_tree` | string | 受け入れた tree id。 |
| `accepted_at` | string | 受け入れた時刻。 |
| `files` | list of strings or null | このワークフローのフォルダの外で違うファイル。すべて、エスケープして並べます。一致すれば `[]`、git が並べられなければ `null`。 |
| `workflow` | string | ワークフロー。 |

<a id="summary"></a>

### `summary`

Object.

| キー | 型 | 意味 |
| --- | --- | --- |
| `stages` | object | 工程ごとに最後に記録した状態。`workflow_acceptance` は受け入れの記録があるときだけ入ります。 |
| `counts` | object | コードレビューの数。`review consolidate` と同じ。レポートがなければ `{}`。 |
| `design_counts` | object | design レビューの `reviewers_ok` と `reviewers_total`。design のレポートがなければ `{}`。 |
| `tokens` | object | `tokens show --json` が出すもの。 |
| `models` | object | ロールごとの `provider`、`family`、`version`。 |
| `reviewers` | list | `id`、`provider`、`model`（テキストに出るとおり）、`status`。並びはテキストと同じ。 |
| `instructions` | list | 効いている指示のソース。各エントリは `status` の `instructions.in_force` と同じ形です。なければ `[]`。 |
| `skipped` | object | `refused`、`refused_by`、`design_refused`、`panel_reduced`。名前は `optimization report --json` と同じ。 |
| `resume` | object | 新しいセッションでこのワークフローを続ける方法。`workflow`（id）、`argument`（`--workflow <id>`）、`env`（`{"DEV_ORCHESTRA_WORKFLOW": "<id>"}`）。ワークフローの id がないときは `null`。[新しいセッションで続ける](workflow.md#continuing-in-a-new-session) を参照。 |
| `acceptance` | object or null | `status` と同じ。受け入れが記録されていなければ `null`。 |

<a id="projects"></a>

## Project

試験的な機能です。これらのコマンドとキーは、今後のリリースで変わることがあります
（[cli](cli.md#project)）。ここでのパスはリポジトリのルートからの相対パスで、区切りは `/` です。
ただしリポジトリの外の `projects.dir` の下にあるものは絶対パスです。pid、プロセスの状態、期限、plan の
ハッシュはどれも出しません。

<a id="project-init"></a>

### `project init`

Object.

| キー | 型 | 意味 |
| --- | --- | --- |
| `project` | string | Project の id。 |
| `title` | string | そのタイトル。 |
| `created_at` | string | 作った時刻。 |
| `project_file` | string | その `project.md`。 |
| `definition_dir` | string | その定義のフォルダー。 |
| `state_dir` | string | そのローカルの状態のフォルダー。ワークスペースの中です。 |
| `definitions_in_workspace` | boolean | 定義がワークスペースに置かれているか（`projects.dir` がない）。 |

<a id="project-task-new"></a>

### `project task new`

Object.

| キー | 型 | 意味 |
| --- | --- | --- |
| `project` | string | Project の id。 |
| `task` | string | タスクの id。 |
| `title` | string | そのタイトル。 |
| `depends_on` | list of strings | 依存先。指定した順に、それぞれ 1 回ずつ。 |
| `undefined_dependencies` | list of strings | そのうちまだ定義されていないもの。 |
| `task_file` | string | その `tasks/<task-id>.md`。 |

<a id="project-list"></a>

### `project list`

Object.

| キー | 型 | 意味 |
| --- | --- | --- |
| `projects` | list | Project ごとに 1 つ、id の順。`id`、`title`、`status`（`ok`、`missing`、`no_definition`、`unsupported_format`、`unreadable`）、`tasks`（定義されている数）、`states`（保存された状態 `draft`、`ready`、`running`、`awaiting-acceptance`、`done`、`rejected`、`on-hold` のそれぞれにあるタスクの数。0 も含みます）、`drift` と `unreadable`（`project show` が並べる数）。 |
| `definitions_dir` | string or null | 定義を置くフォルダー。途中のリンクで拒否されたときは `null`。 |
| `definitions_in_workspace` | boolean | 定義がワークスペースに置かれているか。 |

<a id="project-show"></a>

### `project show`

Object. 値のないものは `null` で、キーはどれも常に出ます。

| キー | 型 | 意味 |
| --- | --- | --- |
| `project` | string | Project の id。 |
| `title` | string | そのタイトル。`project.md` が読めなければ `""`。 |
| `status` | string | `project list` と同じ。 |
| `definition_dir` | string or null | その定義のフォルダー。 |
| `state_file` | string or null | そのローカルの `state.json`。 |
| `tasks` | list | 定義されたタスクごとに 1 つ、id の順。`id`、`title`、`state`（保存された状態）、`shown`（読むべき値。状態そのもの、または `waiting-for-answer`、`awaiting-report`、`no-activity`、`blocked`）、`depends_on`、`waiting_on`（`done` でない依存先。`draft` と `ready` のタスクのとき）、`milestone`、`issue`、`decision`（`kind` と `at`、または `null`）、`workflow`（現在のワークフロー、または `null`）、`workflows`（リンクされたすべてのワークフローの id）、`human`（あなたに求められていること、または `null`）、`next_command`、`hint`、`notes`（文字列のリスト）、`changed_since_confirmed`（タスクのファイルが、最後の確認、またはその後の再開か保留で記録したハッシュのものと違えば `true`。draft、ハッシュ付きで確認されたことのないタスク、ファイルを読めなかったときは `null`）。`workflow` は `id`、`exists`、`not_started`（`project task start` がリンクして、まだ動いていないワークフローなら `true`。ずれではありません）、`in_flight` と `stalled_stages`（工程のリスト）、`plan_approval`（承認の状態、または `null`）、`plan_pending`、`questions_open`（数）、`verdict`（いまは常に `null`）、`status_command` を持ちます。`metrics` はタスクにリンクされたワークフローにかかった量で、それぞれ 1 回だけ数えます（[project](project.md#reading-the-totals)）。`workflows` と `send_backs`（数）、`cost_usd` と `priced`（価格のつかなかった実行があれば `false`）、`tokens`（`input_tokens`、`output_tokens`、`cache_read_tokens`、`cache_write_tokens`、`total_tokens`、`billed_tokens`）と `tokens_complete`、`run_time_seconds` と `run_time_complete`、`from_copy`（`project task report` の写しから取ったワークフロー）、`unread`（読めず、写しもなかったワークフロー）、`reviewers`（レビュアーの実行回数。レビューの工程と役割ごとに 1 つで、`stage`（`review` または `design_review`）、`role`、`runs`、`ids`（実行したレビュアーの id、並べ替え済み）を持ちます。コードレビューが先で、次に役割の順）、`reviewers_complete` を持ちます。フラグが `false` のとき、その数値は下限にすぎません。 |
| `outcomes` | object | `accepted` と `rejected`（いま `done` と `rejected` のタスクの数）、`success_rate`（`accepted / (accepted + rejected)` を小数 4 桁に丸めたもの。どちらも 0 なら `null`）。 |
| `next` | list | いま始められるタスク、id の順。`task`、`command`。 |
| `waiting_on_human` | list | あなたを待っているタスク、id の順。`task`、`shown`、`action`。 |
| `unreadable` | list | 読めなかったもの。`subject`（`project.md`、`tasks/<file>`、`state.json`）、`reason`、`task`（特定のタスクについてでなければ `""`）。 |
| `drift` | list | 定義、ローカルの状態、ワークスペースが食い違うところ。`kind`、`subject`、`message`、`hint`。 |
| `active` | object | 作業中のタスク。`record`（または `null`）と `problem`（なければ `""`）。 |

<a id="project-task-start"></a>

### `project task start`

Object. 拒否したときは標準出力に何も出しません。

| キー | 型 | 意味 |
| --- | --- | --- |
| `project` | string | Project の id。 |
| `task` | string | タスクの id。 |
| `workflow` | string | リンクしたワークフロー。`<project>.<task>-<n>`。 |
| `n` | integer | その番号。 |
| `base_commit` | string or null | タスクが始まったコミット。タスクの最初の開始で記録します。そのときリポジトリにコミットがなければ `null`。 |
| `first_start` | boolean | タスクの最初のワークフローか。 |
| `active` | object | 取ったアクティブ記録。`project`、`task`、`workflow`、`claim`（取るたびに新しい値）。 |
| `steps` | list of strings | 次にすること。新しいセッションで `--workflow <id>` を付けて続け、そのあと `project task report`。理由付きの差し戻しの後は、その理由が最初に来ます。 |
| `notes` | list of strings | `--force` のとき、動いているかどうかを読めなかったワークフロー。差し戻しの後は、保存されたメモを出さなかった理由。 |
| `send_back` | object or null | 差し戻しの後なら `note`（理由。ないか出さないときは `null`）、`at`、`by`（`human`、`model`、または `null`）。ほかの開始では `null`。 |

<a id="project-task-link"></a>

### `project task link`

Object. 拒否したときは標準出力に何も出しません。

| キー | 型 | 意味 |
| --- | --- | --- |
| `project` | string | Project の id。 |
| `task` | string | タスクの id。 |
| `workflow` | string | リンクしたワークフロー。 |
| `state` | string | いまのタスクの状態。`running`、または確認されていないタスクなら `draft`。 |
| `base_commit` | string or null | タスクが始まったコミット。`project task start` と同じ。 |
| `active` | object or null | 取ったアクティブ記録。`project task start` と同じ。draft なら `null`。 |
| `notes` | list of strings | draft が draft のままであること。`--force` のときは、動いているかどうかを読めなかったワークフローも。 |

<a id="project-task-report"></a>

### `project task report`

Object. 拒否したときは標準出力に何も出しません。

| キー | 型 | 意味 |
| --- | --- | --- |
| `project` | string | Project の id。 |
| `task` | string | タスクの id。 |
| `workflow` | string | 報告したワークフロー。 |
| `result` | object | `state.json` のタスクの `results` に加えた項目。`workflow`、`copied_at`、`pr_url`（または `null`）、`summary` と `summary_author`（`"model"`。`--summary` がなければどちらも `null`）、`tree`（作業ツリーのツリー id）、`head`（または `null`）、`base_commit`、`changed_files`（`base_commit` から変わったパス、最大 200 件。それが記録されていないかリポジトリにないときは `null`）と `changed_files_total`、`tokens`（`tokens show` の合計と `complete`、`priced`。または `null`）、`findings`（コードレビューから数えた `accepted`、`rejected`、`other`。レビューがなければ `null`）、`run_time`（`seconds` と `complete`。`project show` と同じ数え方のワークフローの実行時間。その `state.json` を読めなかったときは `null`。古いリリースが作った写しにはありません）、`reviewer_runs`（`project show` の `metrics.reviewers` と同じ形の `entries` と、`complete`。`null` になるときと、ないときは `run_time` と同じ）、`dirty_submodules`。 |
| `active_released` | boolean | アクティブ記録を解放したか。ほかのタスクが持っているとき、または解放できなかったとき（消すべきものを stderr の警告が示します）は `false`。 |
| `notes` | list of strings | 写せなかったものとその理由、アクティブ記録を持っていなかったこと。`--force` のときは、動いているかどうかを読めなかったワークフローも。 |

<a id="project-task-confirm"></a>

### `project task confirm`

Object. 拒否したときは標準出力に何も出しません。6 つの判断のコマンドは同じキーを出します。

| キー | 型 | 意味 |
| --- | --- | --- |
| `project` | string | Project の id。 |
| `task` | string | タスクの id。 |
| `decision` | object | タスクの `decision` として書き、`decision_history` に足した項目。`kind`（`confirmed`、`accepted`、`rejected`、`sent-back`、`held`、`resumed`）、`at`、`by`（`human` か `model`）、`note`（伏せて保存したもの、または `null`）、そのあと `task_hash`（タスクのファイルの sha256。`confirm`、`reject`、`hold`、`resume`）か `tree`（報告の木。`accept` と `send-back`。報告に木がない差し戻しでは `null`）、`workflow`（現在のワークフロー、または `null`）。 |
| `previous_state` | string | 前のタスクの保存された状態。 |
| `state` | string | いまの保存された状態。 |
| `active_released` | boolean | アクティブ記録を解放したか。解放するのは `accept`、`reject`、`hold` だけで、このタスクが持っているときです。 |
| `dependents` | list | このタスクに依存するタスク、id の順。`task`、`shown`（`project show` と同じ）、`startable`（`project show` の `next` にあるか）。 |
| `steps` | list of strings | 次にすること。 |
| `notes` | list of strings | 知っておくこと。無視された前の判断、`by: model`、`accept` では確認の後に変わったタスクのファイルとメモのない `workflow accept` の記録、報告の木がない差し戻し、解放できなかったアクティブ記録。 |

<a id="project-task-accept"></a>

### `project task accept`

Object. キーは [`project task confirm`](#project-task-confirm) と同じです。

| キー | 型 | 意味 |
| --- | --- | --- |
| `project` | string | `project task confirm` と同じ。 |
| `task` | string | `project task confirm` と同じ。 |
| `decision` | object | `project task confirm` と同じで、`tree` を持ちます。 |
| `previous_state` | string | `project task confirm` と同じ。 |
| `state` | string | `project task confirm` と同じ。 |
| `active_released` | boolean | `project task confirm` と同じ。 |
| `dependents` | list | `project task confirm` と同じ。 |
| `steps` | list of strings | `project task confirm` と同じ。 |
| `notes` | list of strings | `project task confirm` と同じ。 |

<a id="project-task-reject"></a>

### `project task reject`

Object. キーは [`project task confirm`](#project-task-confirm) と同じです。

| キー | 型 | 意味 |
| --- | --- | --- |
| `project` | string | `project task confirm` と同じ。 |
| `task` | string | `project task confirm` と同じ。 |
| `decision` | object | `project task confirm` と同じで、`task_hash` を持ちます。 |
| `previous_state` | string | `project task confirm` と同じ。 |
| `state` | string | `project task confirm` と同じ。 |
| `active_released` | boolean | `project task confirm` と同じ。 |
| `dependents` | list | `project task confirm` と同じ。 |
| `steps` | list of strings | `project task confirm` と同じ。 |
| `notes` | list of strings | `project task confirm` と同じ。 |

<a id="project-task-send-back"></a>

### `project task send-back`

Object. キーは [`project task confirm`](#project-task-confirm) と同じです。

| キー | 型 | 意味 |
| --- | --- | --- |
| `project` | string | `project task confirm` と同じ。 |
| `task` | string | `project task confirm` と同じ。 |
| `decision` | object | `project task confirm` と同じで、`tree` を持ちます。 |
| `previous_state` | string | `project task confirm` と同じ。 |
| `state` | string | `project task confirm` と同じ。 |
| `active_released` | boolean | 常に `false`。 |
| `dependents` | list | `project task confirm` と同じ。 |
| `steps` | list of strings | `project task confirm` と同じ。 |
| `notes` | list of strings | `project task confirm` と同じ。 |

<a id="project-task-hold"></a>

### `project task hold`

Object. キーは [`project task confirm`](#project-task-confirm) と同じです。

| キー | 型 | 意味 |
| --- | --- | --- |
| `project` | string | `project task confirm` と同じ。 |
| `task` | string | `project task confirm` と同じ。 |
| `decision` | object | `project task confirm` と同じで、`task_hash` を持ちます。 |
| `previous_state` | string | `project task confirm` と同じ。 |
| `state` | string | `project task confirm` と同じ。 |
| `active_released` | boolean | `project task confirm` と同じ。 |
| `dependents` | list | `project task confirm` と同じ。 |
| `steps` | list of strings | `project task confirm` と同じ。 |
| `notes` | list of strings | `project task confirm` と同じ。 |

<a id="project-task-resume"></a>

### `project task resume`

Object. キーは [`project task confirm`](#project-task-confirm) と同じです。

| キー | 型 | 意味 |
| --- | --- | --- |
| `project` | string | `project task confirm` と同じ。 |
| `task` | string | `project task confirm` と同じ。 |
| `decision` | object | `project task confirm` と同じで、`task_hash` を持ちます。 |
| `previous_state` | string | `project task confirm` と同じ。 |
| `state` | string | `project task confirm` と同じ。 |
| `active_released` | boolean | 常に `false`。 |
| `dependents` | list | `project task confirm` と同じ。 |
| `steps` | list of strings | `project task confirm` と同じ。 |
| `notes` | list of strings | `project task confirm` と同じ。 |

<a id="agents"></a>

## エージェント

試験的な機能です。これらのコマンドとキーは、今後のリリースで変わることがあります
（[cli](cli.md#agent)）。エージェントはどれもオブジェクトで、2 つのコマンドで同じキーを持ちます。

- `id`、`name`（string）: エージェントの id と、その中の名前。
- `kind`（string）: `role`、`tier`、`code-reviewer`、`design-reviewer`、`judge`。
- `does`（string）: `orchestrate`、`design`、`implement`、`fix`、`code review`、`design review`、`judge`。
- `specialty`（string）: レビュアーの `role`。それ以外は `general`。
- `provider`（string）、`model`（object: `family`、`version`）。
- `resolved`（string or null）: 解決したモデル。`--fast` のときと、解決できなかったときは `null`。
- `resolution`（string）: `ok`、`not-checked`（`--fast`）、`cli-missing`、`unknown-provider`、
  `unresolvable-model`、`adapter-error`。
- `candidates`（list）: `id`（tier の id。レビュアーの high-risk のモデルでは `null`）、`provider`、`family`。
- `permission`（string）: `write` か `read-only`。
- `enforcement`（object）: `status`（provider の読み取り専用の報告の状態、`not-checked`、`cli-missing`、
  `unknown-provider`、`error`、書き込む席では `not-needed`）、`detail`、`line`（`doctor` と同じ言い方の状態）、
  `problems` と `notes`（list of strings: この席の拒否と警告）。
- `timeout`（object）: `seconds`、`source`（`project`、`global`、`default`）。
- `budgets`（object）: 席が使う `budgets` のキーとその値。
- `instructions`（object）: `present`、`chars`、`sources`。`sources` の各項目は `status` と同じく `role`、
  `layer`、`kind`、`path`、`chars`、`problem` を持ち、席自身のものは `reviewers.<name>` か
  `design_reviewers.<name>` と読みます。本文は出しません。
- `options`（list of strings）: 席のオプションの名前。値は出しません。
- レビュアーだけ: `when`（string or null。`always` なら `null`）、`origin`（string。`reviewer list` と同じ
  ラベル）、`from_code_panel`（boolean）。
- tier だけ: `of`（string。そのロールの id）。

<a id="agent-list"></a>

### `agent list`

Object.

| キー | 型 | 意味 |
| --- | --- | --- |
| `fast` | boolean | `--fast` を付けたか。 |
| `agents` | list | すべての席。形は上のとおりで、順番は文章の出力と同じです。 |
| `notes` | list of strings | provider とモデルの解決が言ったこと。それぞれ 1 回ずつ。 |

<a id="agent-show"></a>

### `agent show`

Object.

| キー | 型 | 意味 |
| --- | --- | --- |
| `fast` | boolean | `--fast` を付けたか。 |
| `agent` | object | その席。形は上のとおりです。 |
| `notes` | list of strings | `agent list` と同じで、この席についてのもの。 |
