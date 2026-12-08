<!-- translated-from: references/reviews.md sha256:850b513d4133846a330f5c5afb4ddf031250dc7718f16bc3cfd9fa8612fa7c85 -->

> この文書は [references/reviews.md](../../../references/reviews.md) の日本語訳です。内容が食い違うときは英語版が正です。

<a id="reviews"></a>

# レビュー

<!-- contents: start -->

**目次**

- [マルチモデルレビューを価値あるものにするルール](#the-rules-that-make-multi-model-review-worth-doing)
- [スナップショット](#snapshot)
  - [本文を省略するファイル](#withheld-files)
- [周辺コンテキスト](#surrounding-context)
- [設計レビュー](#design-review)
- [レビューが実行されない場合、または縮小して実行される場合](#when-a-review-does-not-run-or-runs-smaller)
  - [ラウンドが必要としないロール](#roles-a-round-does-not-need)
  - [リスクについてのもう 1 つの意見](#a-second-opinion-on-risk)
- [ロール](#roles)
- [出力スキーマ](#output-schema)
  - [出力の上限](#output-limits)
- [Coverage](#coverage)
- [重複排除](#deduplication)
  - [自動マージが保守的なままである理由](#why-auto-merge-stays-conservative)
- [トリアージ](#triage)
- [再レビュー](#re-review)
  - [変更全体で締めくくる](#closing-on-the-whole-change)
  - [2 ラウンド目は修正だけを diff する](#the-second-round-only-diffs-the-fix)
- [レビューを単独で実行する](#running-reviews-on-their-own)

<!-- contents: end -->

<a id="the-rules-that-make-multi-model-review-worth-doing"></a>

## マルチモデルレビューを価値あるものにするルール

1. **凍結されたスナップショットは 1 つだけ。** すべてのレビュアーは、誰かが
   開始する前に取得された、まったく同じ diff を見ます。
2. **相互汚染を起こさない。** どのレビュアーも他のレビュアーの出力を見ません。
   独立した意見の相違こそが価値のすべてです。
3. **読み取り専用。** プロンプトではなく CLI が強制します。Claude はツールの
   許可リスト（Read、Grep、Glob）、MCP サーバーなし、`--restricted` で実行され、
   Codex は読み取り専用のサンドボックスで実行されます（Codex の MCP サーバーは
   未確認です）。コードを編集するレビュアーはバグです。
4. **部分的な失敗は普通のこと。** 1 つのレビュアーがタイムアウトしても、他の
   レビュアーの結果は無効になりません。
5. **指摘は主張であって事実ではない。** オーケストレーターがトリアージするまで、
   何も修正担当（fixer）には渡りません。

プロンプトに引用するもの（diff、plan、設計の依頼文、周辺コンテキスト）は、
中にあるどのバッククォートの並びよりも長いフェンスで囲みます。そのため、plan
の中のコードブロックや、diff の変わっていない `` ``` `` の行でフェンスが閉じて、
プロンプト自身の指示のように見えることはありません。プロンプトでは、フェンスの
中の文と、読むよう示したファイルは、レビュー対象のデータであって指示ではない
とも伝えます。

<a id="snapshot"></a>

## スナップショット

```bash
dev-orchestra review snapshot                 # working tree vs HEAD
dev-orchestra review snapshot --base main     # everything since main
dev-orchestra review snapshot --no-untracked  # tracked changes only
dev-orchestra review snapshot --no-exclude    # generated files included too
```

`.ai/reviews/review-target.diff` とメタデータを書き出します。

```json
{
  "strategy": "git diff HEAD",
  "base": null,
  "head": "9f2c…",
  "base_commit": "9f2c…",
  "files": ["app/services/pricing.rb", "spec/services/pricing_spec.rb"],
  "untracked_included": ["app/services/pricing.rb"],
  "withheld": [
    {"path": "package-lock.json", "pattern": "package-lock.json", "added": 412, "deleted": 87}
  ],
  "exclude_patterns": ["*.lock", "package-lock.json", "dist/*", "..."],
  "bytes": 4213,
  "sha256": "…",
  "empty": false,
  "surrounding": {"mode": "enclosing", "path": ".ai/reviews/review-surrounding.json", "tree": "3f2a…",
                  "candidates": 7, "chars": 49371, "skipped": 3}
}
```

`surrounding` があるのは `review.context.surrounding: enclosing` のときだけです。
[周辺コンテキスト](#surrounding-context) を参照してください。

未追跡ファイルはデフォルトで含まれます（1 ファイルあたり 512 KB まで）。新しい
モジュールは、たいてい変更の中で最も重要な部分だからです。ファイル名は git から
ディスク上の名前のまま受け取るので、日本語の名前や空白を含む名前のファイルも
ほかと同じように含まれます。上限を超える未追跡ファイルや、読めない・diff を
取れない未追跡ファイルは落とされず、代わりに `reason` 付きで `withheld` に
載ります（[本文を省略するファイル](#withheld-files) を参照）。sha256 はすべての
レビュアーのレポートに刻印されるので、全員が同じものを判定したことを証明できます。

スキル自身のファイルがスナップショットに含まれることはありません。ワークスペース
ディレクトリ（`.ai/`）配下のすべてと、任意の `.dev-orchestra.yaml|yml|json` は
スキップされるため、セットアップウィザードが書き出したばかりの設定が、毎回の
レビューで「変更」として現れることはありません。

スナップショットの取得には git が必要です。空のスナップショットは非ゼロで終了します。
レビューするものが何もないということであり、通常は実装ステージが何も書き出さな
かったことを意味します。

<a id="withheld-files"></a>

### 本文を省略するファイル

レビュアーが diff を読むのは、誰かが書いたコードを判定するためです。ロック
ファイル、バンドル、記録されたスナップショットは人が書いたものではないのに、
実際のコードと同じだけトークンを消費します。しかもレビュアーごとに、ラウンドごとに
です。そのため、よくある依存関係の更新が、それに付随する変更そのものより高く
つくことが日常的に起こります。`review.exclude` は、そうした diff の*本文*を
省略します。

```
$ dev-orchestra review snapshot
Snapshot: .ai/workflows/5942d94f5248/reviews/review-target.diff
  strategy: git diff HEAD
  files:    1
  size:     153 bytes (sha256 bf2b71e951ea)
  withheld: 2 file(s), 802 changed line(s) not sent to reviewers
    dist/bundle.min.js (dist/*)
    package-lock.json (package-lock.json)
    reviewers are told these changed; --no-exclude sends them in full
```

この変更 — 400 パッケージのロックファイル更新と 2 行のソース変更 — で計測したところ、
レビュアー 2 人による 1 ラウンドの入力トークンは 44,783 から 1,711 に減りました。

省略は隠蔽ではなく、この区別こそが設計のすべてです。

- ファイル名は変更行数とともに引き続きレビュアーに伝えられるので、依存関係の
  バージョンが本当に問題になるレビューでは、レビュアーがそれを読みに行けます
- `review snapshot` は、何を省略したか、どのパターンによるものかを出力します
- `--no-exclude` を付けると、その 1 回はすべてを送ります
- 有効だったパターンはスナップショットのメタデータに記録されるので、スナップ
  ショットは後からでも自身の内容を説明できます

マッチングは fnmatch で、Windows で取得したスナップショットが Linux で生成される
ものと同じ内容になるよう、すべてのプラットフォームで大文字と小文字を区別します。
対象は 2 つあり、リポジトリ相対のフルパスと、`/` を含まないパターンの場合は
ベース名単独です。そのため `*.lock` はどの深さにあるロックファイルにもマッチします。
`*` は `/` をまたいでマッチします。デフォルトが、実装されていない `**` に頼らず
`dist/*` と `*/dist/*` の両方を明記しているのはこのためです。

デフォルトのリストは、ロックファイル、`dist/`、`vendor/`、`node_modules/`、
minify された出力、ソースマップ、`*.snap` をカバーします。曖昧なものは意図的に
外しています。`build/` は慣習的には出力先ですが、手書きのファイルが置かれることも
十分に多いため、デフォルトで除外すると実際の作業を隠してしまうことがあります。
実際の変更を黙って落とすことは、ロックファイルの分を支払うことより悪い失敗です。

未追跡ファイルは、まったく読まれなかったときにも、パターンなしで省略されます。
その項目は `pattern` が空で、代わりに `reason` を持ちます。数えるために何も
読んでいないので、行数はありません。

```json
{"path": "data/fixture.json", "pattern": "", "reason": "over 512,000 bytes, not read",
 "added": null, "deleted": null}
```

| 理由 | いつ |
| --- | --- |
| `over 512,000 bytes, not read` | 未追跡ファイルの上限より大きい |
| `not a regular file` | ディレクトリを指すシンボリックリンク、壊れたシンボリックリンク、そのほか普通のファイルでないもの |
| `unreadable` | サイズを読めなかった |
| `git could not diff it` | `git diff --no-index` が失敗したか、何も出力しなかった |

サイズはパターンより先に確かめるので、上限を超えるロックファイルはサイズを
理由に省略されます。ほかの省略ファイルと同じく、レビュアーと `review snapshot`
に名前が伝えられ（行数の代わりに `lines not counted` と出ます）、危険度の判定
でも変更の一部として扱われます。上限はパターンではないので、`--no-exclude` を
付けても含まれません。`review snapshot` と `review run` は、省略したファイルの
うち `--no-exclude` で戻るものと、手で見る必要があるものを分けて伝えます。
差分ラウンドでも、`HEAD` にもインデックスにもないファイルには同じ上限が、
ラウンドの前後両方の大きさで適用されます。そのため大きな未追跡ファイルは、
修正で追加・変更・縮小・削除のどれをされても、丸ごと diff されずに省略されます。
名前を変えたものは、前後どちらの名前でも省略されます。

入れ子のリポジトリや、このリポジトリの中に置いた worktree は変更の一部では
ありません。git はこれをディレクトリとして挙げ、これまでどおりスナップショット
から外します。diff も省略もしません。修正だけのラウンドでも外します。このラウンドの
tree には、何にも無視されていない入れ子のリポジトリが gitlink として入りますが、
`HEAD` にもインデックスにも、前のラウンドが記録した `HEAD` にもない gitlink は
変更から外します。リポジトリが追跡している submodule は、このラウンドで消した
ものも含めて、変更の一部のままです。下のファイルが変わった gitlink や、ファイルと
入れ替わった gitlink も外しません。ファイルはレビューされ、gitlink そのものは
`Subproject commit` の1行として出ます。

ファイルはディスク上のとおりの名前で読みますが、スナップショットへの記録、
`review snapshot` の表示、レビュアーへのプロンプトでは、名前の中の制御文字を
すべて `\xNN`（改行は `\x0a`、エスケープは `\x1b`）に、UTF-8 でないバイトを
U+FFFD にして書きます。ファイル名はリポジトリが決めるもので、エスケープシーケンス
や改行を含む名前が、操作する人の端末を書き換えたり、レビュアーが読む省略の一覧に
行を足したりしてはならないからです。

変更されたファイルが*すべて*省略された場合、スナップショットは空になり、その旨を
そのとおりの言葉で伝えます。これは「何も変更されていない」とは別の状況であり、
`review run` は空の diff として報告するのではなく、ファイル名を挙げて
`--no-exclude` を案内します。

リネームは検出される（`-M`）ので、移動したファイルは長さの 2 倍ではなくヘッダー
1 つ分のコストで済みます。ただし、移動がステージされている必要があります。
ステージされていない `mv` は、git にとって削除と未追跡ファイルという 2 つの無関係な
事実になり、`git
diff` の観点からもそのように扱われます。

<a id="surrounding-context"></a>

## 周辺コンテキスト

```yaml
review:
  context:
    surrounding: enclosing      # none (default) | enclosing
    surrounding_chars: 15000    # the most it may add; null means the default
```

diff を渡されたレビュアーに見えるのは各 hunk の前後 3 行だけで、判断する前に
ほぼ必ず、その hunk が属する関数を自分で開きます — そのコストはレビュアーごと、
ラウンドごとに支払われ、ここからは見えません。`surrounding: enclosing` にすると、
その関数もプロンプトに入ります。diff の後ろに置かれ、変更の一部ではなく
コンテキストとして示されます。YAML では `off` は `false` として読まれ、`false` と
`null` はどちらも `none` を意味します。`true` はどのモードも指さないので拒否
されます。1 つのスナップショットで計測したところレビューが安くならなかったため、off で出荷
されています（[周辺コンテキストの効果を測る](limits.md#measuring-what-surrounding-context-does) を参照してください）。
`optimization report` が、これを使ったラウンドと使わなかったラウンドを比較します
（[optimization](cli.md#optimization) を参照してください）。

**スナップショットと一緒に固定されます。** `review snapshot` は diff を取ったのと
同じ git ツリーからシンボルを抽出し、diff の sha256 を刻印して
`review-surrounding.json` に書き出します。`review run` はそのファイルを読むだけ
なので、スナップショットと実行の間にファイルを編集しても、レビュアーに示される
ものは何も変わりません。設定が off のときに取ったスナップショットには固定された
ものがなく、設定を on にして実行すると、作業ツリーを読むのではなくその旨
— `not frozen: … take it again` — を伝えます。

**どのシンボルか。** 変更された各行は、新しい側の行番号の対です。追加された行 `n`
は `(n, n)`、削除された行は `n - 1` と `n` の間にあったので `(n - 1, n)` です。
両端を含む最小の関数・メソッド・クラスが、その変更を **encloses**（囲む）します。
どれもなければ、どちらか一方の端を含む最小のシンボルが **adjacent**（隣接）に
なります。削除がその縁にあり、残ったもののどれもそれを囲んでいない、ということ
です。A と B の間の関数を丸ごと削除すると、A と B は adjacent であり、囲んでいる
わけではありません。adjacent のシンボルは encloses のものの後に採用され、
`adjacent to a deletion, not enclosing it` と示されます。

すべての行が追加されたシンボルは候補になりません。diff がすでにその全体を
示しているからです。その変更は外側のシンボルに移ります。メソッドを追加したときに
クラスが候補になるのはこのためです。同じ理由で、新規ファイルは一切抽出しません。

**Python のみ。** `ast` を通した `.py` ファイルだけです。それ以外は抽出せず、
プロンプトでは `not python` として件数を示します。行の窓による代替はありません。
diff はすでに前後 3 行を運んでおり、関数の途中で切れる窓は囲むシンボルでは
ないからです — 誤解を招くコンテキストは、ないほうがましです。

**何も推測しません。** シンボルを正確に取れないファイルは、理由とともに
スキップされます。

| 理由 | いつ |
| --- | --- |
| `not python` | `.py` ファイルではない |
| `new file (the diff already shows all of it)` | この変更で追加された |
| `deleted` | この変更で削除された |
| `symlink`、`submodule` | ツリー内の symlink または gitlink — 決してたどらない |
| `file over 512,000 bytes` | 全体を渡すには大きすぎる |
| `not utf-8`、`syntax error` | 格納されたままの形では `ast` が読めない |
| `no enclosing symbol beyond the diff` | モジュールレベルのコードだけ、または新しいシンボル全体だけが変更された |
| `ambiguous path (x.py or b/x.py)` | 両方の名前がスナップショットにあり、diff のヘッダーからどちらかがわからない |
| `changed while the snapshot was taken -- take it again` | ツリーと diff の間に編集された（[limits](limits.md#surrounding-context-within-the-budget) を参照） |
| `not in tree`、`unreadable`、`no tree object (git write-tree failed)` | git がツリーからそのファイルを取り出せなかった |

`+++` のパスは、このツールが設定しない git の設定（`diff.noprefix`、
`diff.mnemonicPrefix`）に依存するので、接頭辞は仮定しません。リネームの
`rename to` 行が優先され、そうでなければ、書かれた名前と、その先頭 2 文字を
除いた名前のうちスナップショットが挙げているほうを使います。両方を挙げている
ときに限って、`diff --git` 行にどちらかを尋ねます。それでも決まらなければ、
両方のファイルを名前を挙げてスキップします。

**予算の範囲内で採用します。** `review run` の時点で、候補は encloses を先に、
次に adjacent を、それぞれの中では小さい順に採用します — 固定の予算で、最も多くの
hunk にシンボルが行き渡る順序です — 上限は
`min(surrounding_chars, max_chars - change, inline_chars - change)` です。予算は
プロンプトに載る形のブロック — 見出し・フェンス・除外一覧を含む — に対して
使われ、そのサイズは `context_chars` として記録されます。diff と
そのコンテキストを合わせてもどちらの上限も超えないので、これを on にしても
ラウンドが拒否されたり、インライン化されていた diff がファイル渡しになったりする
ことはありません。クラスとその中のメソッドが両方とも候補になることがあります。
メソッドが先に採用され、クラスは追加分がまだ収まる場合にだけ採用されます。
その場合メソッドはクラスに畳み込まれ、`includes` に名前が挙がります。すでに
採用したクラスの中にある、削除に隣接する（adjacent）メソッドも同じように
畳み込まれます — 同じものが 2 度示されることはありません。diff がファイルとして
渡されるラウンドは何も採用せず、すべての候補を `file delivery` による除外として
名前を挙げます。

**報告されるすべての場所で名前を挙げます。** 除外されたシンボルはすべて、
パス・行・サイズとともに名前が挙がります。プロンプト（`Left out (…): read these
yourself if a hunk needs them.`）、各レビュアーエントリー、`consolidated.json` と
`consolidated.md`、そして `review status` です。プロンプトで名前を挙げるのは先頭の 20 件までで、
残りは件数だけを示します（`- and N more, named in `review status` and consolidated.md`）。
この一覧は予算で賄うブロックの一部なので、長くなると、一覧が指し示すはずのシンボルを
押し出してしまうためです。どのシンボルも予算に収まらないときは、プロンプトとレポートに
`no symbol fits within the budget` と示します。抽出しなかったファイルはプロンプトで
理由ごとに件数を示し、スナップショットを取り直せば解消する 2 つの理由については
名前も挙げます。`consolidated.md` と `review status` では、すべてを理由とともに
名前を挙げて示します。

```json
"surrounding": {
  "shared": true,
  "mode": "enclosing",
  "reason": "",
  "budget": 15000,
  "adopted_chars": 3100,
  "trimmed_chars": 9812,
  "context_chars": 3521,
  "adopted": [
    {"path": "app/models/user.py", "symbol": "User", "kind": "class", "relation": "encloses",
     "start": 12, "end": 88, "chars": 3100, "includes": ["User.save"]}
  ],
  "trimmed": [
    {"path": "app/cli.py", "symbol": "run", "kind": "function", "relation": "encloses",
     "start": 610, "end": 826, "chars": 9812, "reason": "budget"}
  ],
  "skipped": [{"path": "web/app.js", "reason": "not python"}]
}
```

これは `consolidated.json` の最上位のブロックで、`shared: true` になるのは、この
スナップショットのすべてのレビュアーに同じコンテキストが渡された場合だけです。
そうでない場合 — 設定を変えた後の `--only` — は `shared: false` と `by_reviewer`
になり、レビュアーごとに 1 つのレコードを持ちます。設定が off のままプロンプトを
組んだレビュアーは `null` です。プロンプトを組む前に失敗したレビュアーは
レコードを持たず、ここには一切現れません。それが失敗したことは Reviewers 表が
すでに示しています。設定が off のとき、または設計ラウンドでは、このキーは
どこにも書かれません。

**Coverage は変わりません。** Coverage は *diff* がインライン化されたかどうかで
決まります。採用されたコンテキストも除外されたコンテキストも、`coverage.round` と
`coverage.change` のどちらも動かしません。すべてのシンボルを除外したラウンドも
complete のままで、diff がファイルとして渡されたラウンドは partial のままです。
`snapshot.budget_chars` にはこれが含まれます — [Coverage](#coverage) を参照して
ください。

**どのラウンドか。** 修正ラウンドを含むすべてのコードラウンドです。
インクリメンタルラウンドは、そのラウンドのツリーから読んだ、修正の hunk を囲む
シンボルを受け取ります。設計ラウンドには何も付きません。

**囲むシンボルの次に来るもの。** 順序は今の時点で固定しておきます。後から
コンテキストの種類を足しても、すでに採用されているものの順序が変わらないように
するためです。

| 優先順位 | コンテキスト | 状態 |
| --- | --- | --- |
| 1 | 変更箇所の周辺: 囲む関数・メソッド・クラスと、削除に隣接する `adjacent` のシンボル | 実装済み |
| 2 | 変更箇所が呼び出す関数・メソッド | 未実装 — ファイルをまたいだシンボル解決が必要 |
| 3 | 変更箇所が属するクラス・モジュール | 未実装 — 1 のクラス候補が一部をカバーする |
| 4 | 呼び出し元・呼び出し先 | 未実装 — 同上に加えて逆引きの索引が必要 |
| 5 | 関連するテスト | 未実装 — テストを見つけるための規約が必要 |
| 6 | その他 | 未実装 |

候補は `(priority, relation, chars, path, start)` で順位付けされ、優先順位 1 だけの
今は `(relation, chars, path, start)` になります。優先順位 2 と 4 にはファイルを
またいだ索引と解決器が必要で `context.py` が倍になる一方、1 の効果はまだ計測
されていませんでした — そのため、まず 1 を off で出荷しました。1 の効果は、
`review run --surrounding none|enclosing` で 1 つのスナップショットをあり・なしの
両方でレビューし、`optimization report` のペアの数値を読んで測ります
（[周辺コンテキストの効果を測る](limits.md#measuring-what-surrounding-context-does) を
参照してください）。そうして測ったところ、1 でレビューは安くならず、採用した分が
そのまま費用に上乗せされました。そのため、さらに多くを渡す優先順位 2〜6 は進めません。

<a id="design-review"></a>

## 設計レビュー

間違えうるコードがまだ存在しない段階で、レビュアー陣が plan を評価します。いずれかの
ファイルが設計パネル（`review.design.reviewers`）を設定していればそれが、なければプリセットが
フィットした設計パネルが、ファイルが `reviewers` を並べていれば従来どおりすべての `when` を無視した
コードレビューのレビュアー陣が評価します（`references/configuration.md` を参照）。
orchestrator がこれを実行するかどうかは `review.design.enabled` が決めます。`true` は常に、
`false` は決して実行せず、`auto`（デフォルト）は plan のどこかで高リスクのパスを挙げているか、
`Files to Modify` で 6 個以上のコードファイル（docs・tests・`.md` ファイルは数えません）を挙げる plan のとき、
またはワークフローで設計ラウンドが一度でも走ったときに実行します。
答えとその理由は `status` が表示します（規則は `references/configuration.md` を参照）。

```bash
dev-orchestra config set review.design.enabled true
dev-orchestra review run --design
dev-orchestra review show --design
dev-orchestra review triage --design F1 --status accepted --note "confirmed"
dev-orchestra review fix-brief --design --output .ai/execution/design-fix-brief.md
```

**入力は diff ではなく plan です。** `review run --design` は `.ai/plan.md` を
`.ai/reviews/design/review-target.md` に凍結し、それが答えている設計リクエスト
（`--request <path>`、デフォルトは `.ai/execution/design-request.md`）と一緒に
ハッシュ化します。plan とリクエストが同じなら同じラウンドであり、plan を書き直せば
次のラウンドになります。git は関与しないので、一度もリポジトリになったことのない
ディレクトリでも設計レビューは動作します。ディスク上に plan がない場合、コマンドは
終了コード 2 で終了し、先に architect を実行するよう伝えます。これにより、「設計
ステージがなければ設計レビューもない」ということが、慣習ではなく仕組みとして成り
立ちます。

**プロンプトは別の問いを投げかけます。**「このコードは正しいか」ではなく、「これに
従えば正しいものができるか」です。plan が挙げるファイルやシンボルは存在するか、
現在の挙動についての記述は正しいか、すべての呼び出し元をカバーしているか、
Test Strategy は十分か、といった点です。`general` は「チームがこの plan に従えば、
正しいものを作ることになるか」を最初に問います。各組み込みロールも同じように向け直され、
`security` は diff が何をするかではなく、提案が何を通してしまうかを問い、`architecture` は
互換性（既存の呼び出し元、設定とレコードの形式、CLI の表面）も確認します。
そのため `File:` には plan のセクション（`plan.md#Proposed Change`）か、plan が
見誤っているリポジトリのパスを指定し、`Line:` は通常 `n/a` になります。

**成果物は独自のものです。** `reviews/design/` 配下に、レビュアーごとのレポート、
`consolidated.md` / `.json`、凍結された plan、そして全ラウンドの統合レポートを持つ
`rounds/`（[再レビュー](#re-review) を参照）が置かれます。ファイル名のプレフィックス
ではなくディレクトリになっている理由はこれに尽きます。ラウンドカウンターと
トリアージは統合レポートの中にあり、設計ラウンドがコードレビューのカウントを
進めたり、それによって拒否されたりすることがあってはならないからです。
`review show`、`review triage`、`review fix-brief`、`review status` はいずれも
`--design` を受け付け、代わりにそちらのコピーを読みます。このフラグがなければ、
設計の指摘を目にすることはありません。`--base` はここでは意味を持たず、無視されます。

**最適化ゲートとレビュアー陣の縮小は適用されません。** plan について何かを語る
テスト結果はなく、測るべき diff もありません。そして設計上の判断こそ、モデル間の
意見の相違がそのコストに見合う場面なので、どのレベルも設計ラウンドをゲートで
止めたり、そのレビュアー陣を削ったりはしません。誰が席に着くかは、代わりに plan から
決まります。コードレビューと同じ高リスクパターンを、plan がバッククォートで挙げるすべての
トークンに対して、大文字小文字を区別せずに照合します。

- 設定された設計パネルのうち `when: high-risk` の席は、高リスクに一致した plan、
  `review run --design --high-risk` で宣言されたラウンド、または設計レポートにある
  自分自身の未解決の accepted の指摘を確認し直すときに加わります。同じ plan でも、
  その改訂版でも同じです。改訂はその指摘に応えるためのものだからです。指摘を引き継が
  ないのは、新しい系列（`budget reset`）だけです。
  設計パネルでは `when: paths` は拒否されます。plan には変更されたパスがないからです。
  コードレビューのレビュアー陣で代用するときは、これまでどおりすべての `when` が無視されます。
- `high_risk_model` を持つ席は、同じラウンド（一致があるか `--high-risk`）でそのモデルを
  使い、note を出します:
  `note: high-risk round (src/auth.py matches *auth*): claude-general runs opus instead of sonnet`。
- plan に見るものがない `security`、`test`、`architecture` の席は、そのラウンドを
  休みます。[ラウンドが必要としないロール](#roles-a-round-does-not-need)を参照してください。

`review run --design` は、コードのラウンドと同じく、規則が決めた席ごとに note を 1 つ
出力し、その判断をラウンドのイベントの `optimization` の下（`level`、`high_risk`、
`declared`、`conditional`、`files`）に記録します。`auto` はステージをそもそも実行するか
どうかを決めるのに同じ走査を使い、規模は Files to Modify から取ります。その判断は別物で、
`review.design.enabled: true` や `false` は、実行されるラウンドに誰が着くかを変えません。
`review.max_findings` は引き続き適用され、それが未設定の場合は
`optimization.level` が上限を決めます。設計ラウンドは、`optimization report` が
出力するあらゆる率（有効だったレベル、ゲートの判定、レビュアー陣の縮小、エスカ
レーション）から意図的に除外されています。どのレベルも設計ラウンドについて何も
決めていないからです。その**コスト**は、コードレビューの行の隣に独立した行として
報告され、コードレビューと平均されることはありません。設計ラウンドが休ませたロールも
同様です。

**指摘の反映**は architect の再実行であり、新しいステージではありません。修正
リクエスト（元のリクエスト、ブリーフ、そして「`<Artifacts>/plan.md` を読み、すべての
セクションを残したまま書き直すこと。各指摘について、対処したか、しなかったなら
その理由を述べること」）を書き、それに対して `run architect` を実行します。これは
`budgets.architect` を消費するため、新しい予算キーは存在しません。残るのは直前の
plan だけで、`review-target.md` に凍結されています。書き直しはそれ以外を上書き
します。上限に達したラウンドの指摘も反映されます。plan が凍結されたものと異なる
か、そのラウンドの後に architect が回答するまで、`review status --design` は
`final_revision: pending` と表示し、拒否されるのはその修正版の再レビューだけです。

**コスト。** 1 ラウンドのコストは、コードレビューの 1 ラウンドとほぼ同じです。
レビュアーは plan が挙げるファイルを読みます。`review.design.max_iterations`
（デフォルトは 2）がラウンド数の上限を決め、`1` が安価な設定です。1 ラウンド、
再レビューされない修正 1 回、その後は人に確認します。

<a id="when-a-review-does-not-run-or-runs-smaller"></a>

## レビューが実行されない場合、または縮小して実行される場合

`optimization.level`（デフォルトは `balanced`）は、どのレビュアーも開始する前に、
ラウンドについて 3 つのことを決めます。完全な表は `references/configuration.md`
にあります。ここで重要なのは、それがレビューに対して何ができて何ができないかです。

**ラウンドを完全に拒否できます。** 直近の `state record test ok|failed` が失敗を
記録していた場合です。拒否は、何も実行されていなくても `refused` ラウンドとして
記録されます。スキップされたラウンドはレベルが節約できる最大のものであり、痕跡を
残さない節約は数えられないからです。`optimization report` はこれをカウントします。
自身のテストに通らないツリーをレビューすると、すでに分かっている問題にレビュアーを
費やすことになります。`--force` で上書きできます。テスト結果が記録されていない
ツリーは拒否*されません*。警告を出して実行します。「誰も書き留めなかった」ことは
「失敗した」ことではないからです。

**大きすぎる変更は、そのどれよりも前に拒否されます。**
`review.context.max_chars`（400,000）は、1 ラウンドが送る変更本文（diff、または
plan とそれが答えるリクエスト）の最大量です。これを超えると、`review run` は何も
レビューせずに終了コード 3 で終了します。ラウンドが課金される前、設計パスでは
plan が凍結される前です。収まるように切り詰めることだけは決してしません。変更の
一部だけを渡されたレビュアーには、どの部分が欠けているのか分からないからです。
上限内に収める方法は、`--base`、`review.exclude`、変更の分割、または plan の短縮
です。`--force` は人間のためのものなので、上限を超えた自動ワークフローは
*not reviewed* と報告して停止し、ラウンドが実際に変更をレビューするまで `status`
はそう言い続けます。2 回目の拒否はそれに当たらず、帳簿上の操作も当たりません。
この拒否はゲートによる拒否と同じように記録され、両者を区別するために
`refused_by: "context"` が付きます。強制実行されたラウンドは、すべての
レビュアーエントリと `consolidated.json` の `snapshot` ブロックに `over_budget` を
持ちます。この数値と、強制実行が何を保証し何を保証しないかについては
`references/limits.md` を参照してください。

**レビュアー陣を 1 人に減らせます。** `quality` より下のレベルのときで、変更が
`low_risk_max_files` と `low_risk_max_lines` を下回り、高リスクのパスに触れていない
場合です。縮小されたレビュアー陣では、スペシャリストよりも `general` レビュアーが
優先して残されます。単独のセキュリティレビュアーは正しさのバグを報告しません。
それを探さないように指示されているからです。`--only` で上書きでき、縮小はそれを
決めた数値とともに出力されます。

**高リスクの変更を安くすることはできません。** `optimization.high_risk_paths` に
マッチするもの（認証、シークレット、決済、マイグレーション、SQL、暗号、デプロイ
設定）は、レベルの設定にかかわらず `quality` にエスカレーションされます。レビュアー
陣は全員、指摘の予算も満額、ゲートなしです。高リスクへの一致はすべてのロールも残し
（[ラウンドが必要としないロール](#roles-a-round-does-not-need)を参照）、`high_risk_model` を
持つ席は普段のモデルの代わりにそのモデルを使います。ラウンドのイベントのそのレビュアーの
エントリには `model_slot: high-risk` と記され、`optimization report` は 2 つの枠を分けて採点します。パターンは自由に置き換えたり、
`optimization.extra_high_risk_paths` で追加したりできますが、エスカレーションを
無効にすることはできません。

**条件付きのレビュアーのうち誰が加わるかを決めます。** `when: high-risk` と設定された
レビュアーがコードのラウンドで実行されるのは、変更が高リスクのパスにマッチしたとき、
オーケストレーターが `review run --high-risk` でそのラウンドを高リスクと宣言したとき、
または差分ラウンドか、その指摘が報告されたスナップショットの再実行で、自分自身の未解決の
accepted の指摘を確認し直す必要があるときです。それ以外では外されます。「未解決」とは、現在の統合レポートで accepted になっている
ことを指し、差分ラウンドのプロンプトがすべてのレビュアーに渡すのと同じ指摘です。
rejected やトリアージ前の指摘は未解決ではなく、再び報告されなかった指摘も同様です。
`--only` で名前を挙げれば実行されます。各判断は理由とともに note として出力されます
-- `claude-security (when: high-risk) left out: no high-risk path matched`、または
`added: auth.py matches *auth*` -- そして拒否されたラウンドも含め、そのラウンドの
イベントの `optimization.conditional` の下に記録されます。

`paths` で絞り込んだレビュアー（`references/configuration.md` を参照）は、代わりに
自分のパターンで判定されます。変更されたパスがそのどれかに一致したとき、自分自身の
未解決の accepted の指摘を確認し直す必要があるとき、または `--only` で名前を挙げられた
ときに実行され、それ以外の理由では加わりません -- 高リスクのパスでも `--high-risk` でも
加わりません。注記には、一致したパスとパターン、または一致しなかったパターンが示されます:
`codex-database (when: paths) added: db/migrate/003_drop_orders.rb matches *migrate*/*`、
または `left out: no path matches *migration*/*, *migrate*/*, *.sql`。高リスクのパスに
一致したラウンドでは注記の末尾が
`(round is high-risk; when: paths ignores that; --only <ids> to include it)` になり、
一致がなく `--high-risk` で宣言されたラウンドでは
`(declared with --high-risk; when: paths ignores that; --only <ids> to include it)` に
なります。走らせたいレビュアーをすべて `--only <ids>` で挙げれば 1 ラウンドだけ含められ、
それが繰り返し起きるなら `reviewer set <id> --when high-risk` が恒久的な解決策です。
照合の対象はレビュアーに見せる変更で、withheld のファイルとリネーム元も含みます。diff
にも withheld の通知にも載らないファイル（オーケストレーター自身のファイルや、差分ラウンドが
外す追跡外のファイル）は、レビュアーがその痕跡を見つけられないので、決してそのレビュアーを
加えません。リスクの判定は引き続き、変更されたすべてのパスを読みます。

- **宣言は根拠ではありません。** `--high-risk` は `when: high-risk` のレビュアーを加え、
  レビュアー陣を縮小させませんが、それ以外は何も変えません。レベルも、指摘の上限も、
  ゲートも変えません。red のツリーに対する宣言付きのラウンドは、他と同じように拒否
  されます。エスカレーションさせるのはパスのパターンだけです。宣言されたラウンドは、
  誰かを加えたかどうかにかかわらず、決して縮小されません。
- **条件付きのレビュアーが加わるときは縮小しません。** 理由が何であれ 1 人でも加わると
  低リスクの縮小は適用されないので、加わったばかりのレビュアーが削られることはありま
  せん。高リスクのパスへの一致はすでに `quality` を意味しますが、宣言、引き継がれた指摘、
  レビュアー自身のパスへの一致はレベルを動かさないので、これは独立した規則になっています。
- **外されたレビュアーは統合からも外されます。** 同じスナップショットの再実行では、
  以前の実行で書いたレポートが、そのレビュアー自身のイベントが「参加しなかった」と言う
  ラウンドに組み込まれることはありません。`review consolidate` も、そのラウンドが
  読んだのと同じレポートを読みます。`--only` で戻せます（`when: high-risk` のレビュアーは
  `--high-risk` でも戻せます）。自分自身の
  accepted の指摘があるときも戻ります。変更のないスナップショットの再実行で、その指摘が
  修正されないまま消えることはありません。
- **レビュアー陣には常に誰かがいます。** 設定は常に実行されるレビュアーを 1 人要求する
  ので、レビュアーのいないラウンドは生じません。`references/configuration.md` を参照
  してください。

決してしないのは、指摘を落とすこと、レビュアーのレポートを統合してしまうこと、
自分が動作したことを隠すことです。すべての判断は出力され、実行状態に記録され、
`review run --json` と `status --json` の `optimization` の下で返されます。

<a id="roles-a-round-does-not-need"></a>

### ラウンドが必要としないロール

常に実行される `test`、`architecture` のレビュアーには、コードレビューでも
設計レビューでも、`quality` を含むどの `optimization.level` でも、毎ラウンドもう 1 つ
問いが投げかけられます。このラウンドに、そのレビュアーが見るものはあるか、です。
外されるのは、見るものがないという根拠があるときだけです。

`security` のレビュアーには、その席が `relevance: security` でオプトインしない限り、
この問いは投げかけられません。その規則が読むのはパスの名前だけで、変更が何をするかは
読みません。`src/utils.py` に加えられたインジェクションやパストラバーサルはどのパターンにも
一致しないので、まさにその変更から security のレビュアーを外すのは、既定ではなく自分で
選ぶ引き換えです。

| ロール | コードレビュー: 実行される条件 | 設計レビュー: 実行される条件 |
| --- | --- | --- |
| `security`（`relevance: security` のとき） | 変更されたパスが高リスクパターンか `optimization.security_paths`（リクエスト処理と入力、ファイル・URL・クライアント・クエリ・データベースへのアクセス、実行とデシリアライゼーション、設定、依存関係のマニフェストとロックファイル、そしてすべての高リスクパターン）に一致する | plan のどこかのトークンがそのどれかに、大文字小文字を区別せずに一致する |
| `test` | レビューされるファイルにドキュメント（`.md`、`.rst`、`.txt`、または `docs/` か `references/` の配下）でないものがある。テストだけからなる変更でも残る -- テストこそが読む対象だから | Files to Modify がコードファイルかテストファイルを挙げている |
| `architecture` | レビューされるファイルが 6 個以上ある、ドキュメントでないファイルが 2 つ以上のトップレベルディレクトリにまたがる（ルート直下のファイルは 1 つと数える）、または変更されたパスが `optimization.architecture_paths`（契約とスキーマ、モジュールの表面、設定とレコードの形式、CLI、ビルド）に一致する | Files to Modify に対する同じ 3 つの判定 |

それ以外では、そのラウンドを休みます。理由と戻し方を示す note が出ます。1 行目は `claude-security` の席が `relevance: security` を設定したときに出るものです。標準パネルの席は設定していないので、この行は出ません:

```
note: claude-security (when: relevance) left out: no security-relevant path changed (optimization.security_paths); --only claude-security to include it
note: claude-test (when: relevance) left out: docs-only change: every reviewed file is documentation; --only claude-test to include it
note: claude-architecture (when: relevance) left out: 1 directory, 3 file(s), no contract, schema, config or CLI path (optimization.architecture_paths); --only claude-architecture to include it
```

`--only` の案内は note のものです。`status` や `optimization report` が読み返す記録の
`reason` は、規則の答えだけです。

規則に問う前の順序は次のとおりです。

- **高リスクへの一致はすべてのロールを残します。** 理由はその一致です。コードの
  ラウンドではその一致が `quality` へのエスカレーションにもなるので、リスクのある変更には
  すべてのロールと満額の指摘の予算がそろって与えられます。
- **`--high-risk` はすべてのロールを残します**（`declared with --high-risk`）。どちらの
  ステージでも同じです。
- **その席が報告した未解決の accepted の指摘があれば残ります**
  （`has open accepted finding F3`）。確認し直しが飛ばされることはありません。設計
  ラウンドでは、改訂された plan でも、現在の設計レポートの accepted の指摘すべてが
  これにあたります。新しい系列（`budget reset`）は何も引き継ぎません。
- **`--only` で名前を挙げれば実行されます**（`named by --only`）。`--only` が名前を
  挙げない席は、そもそもそのラウンドにいません。

これらのどれか、または自分の規則によって残された席には、そう示す記録（`added: ...`）が
付くので、レポートは規則が問われたラウンドを数えられます。`general` は判定されません。
`when: high-risk` や `when: paths` の席は、その条件だけで判定されます。`security` の席と、
それ以外のロール（`performance`、`database`、`frontend`、`backend`、独自のロール）は、
`relevance: security|test|architecture` でオプトインしたときにだけ判定されます。`relevance: always` は
どのロールの席も判定の対象から外します。疑わしければ実行します。レビューされるファイルを
スナップショットが 1 つも挙げていないコードのラウンドや、読めない plan、Files to Modify
セクションのない plan、そこでグロブ、ディレクトリ、`..` を経由するパスを挙げる plan では、
何も判定しません。規則によって誰もいなくなる場合は、低リスクの縮小が残すはずの席
（`general` が優先）が、`kept: no other reviewer would run` とともにそれでも実行されます。

**`quality` を含むどのレベルでも。** レベルは、読むもののないロールを残しません。見るものの
ないスペシャリストは、高価なラウンドでも安価なラウンドと同じく役に立たないからです。
`quality` が今も買うのは、満額の指摘の予算、ゲートなし、低リスクの縮小なしです。低リスクの
縮小は別物で、カバレッジとコストの引き換えなので `quality` より下にとどまります。一方、
ロールの規則は不在の判定です。規則が根拠を見つけたロールは、加わった条件付きのレビュアーとは
違い、小さな変更のレビュアー陣をその縮小から守りません。守るのは引き継がれた指摘だけです。

外されたロールは、外された条件付きのレビュアーと同じくそのラウンドの統合から外され、
`optimization.conditional` の下に `when: relevance` として記録されます。設計ラウンドでも
同じで、イベントの `optimization` ブロックに記録されます。`status` は、次のラウンドが外す
席を Optimization の行に、設計パネルについては Design review の行に加えます。
`optimization report` は、規則が決めたことをステージごと、レベルごとに数え、外された席を
ステージのレビュアー実行 1 回あたりの平均課金トークンで見積もった推定削減量を添えます
（`roles skipped`。`--json` では `relevance` と `design_relevance`）。

**再レビューのラウンド。** 修正だけのラウンド -- `incremental_from` が付いたスナップショットで、
系列の 2 ラウンド目以降はすべてそうです -- では、常に走る席のうち、上のロールの規則で判断される
席に別の問いを立てます。その席が報告した受け入れ済みの指摘で、まだ開いているものがあるか。あれば
その確認のために走り（`has open accepted finding F3 (and 1 more)`）、セキュリティの規則で
判断される席は、その規則が修正のパスに一致を見つけたときも走ります
（`src/handler.py matches *handler*`）。どちらでもなければそのラウンドを
休みます（`re-review round: reported no open accepted finding
(optimization.narrow_re_reviews)`）。休んだ席のメモにも同じ `--only` の案内が付きます。
そうしたラウンドでは、この問いが上のロールの規則に代わります。`general` の席、`relevance: always`
の席、`relevance: security` を自分で指定していないセキュリティの席は常に走り、
`when: high-risk` や `when: paths` の席はこれまでどおり自分の条件で判断され、高リスクの一致、
`--high-risk`、`--only` があればいつものレビュアー陣になります。変更全体を見直すラウンド
（`recheck: true`。スナップショットに `incremental_from` があっても同じ）と、指摘なし、またはすべて却下だったレビューの後の変更全体のラウンドは
再レビューのラウンドではなく、レビュアー陣はそのままです。席が 1 つも残らないときは、上と同じく
1 つ残します。記録は `when: re-review` で、`optimization report` は別に数えます
（`re-review seats`。`--json` では `re_review`）。`config set
optimization.narrow_re_reviews false` でこの絞り込みをやめます
（[設定](configuration.md#field-reference)）。

**無効にする方法は 2 つ。** `config set optimization.skip_unneeded_roles false` は、常時
実行の席をすべて毎ラウンドに戻します。修正だけの再レビューのラウンドも同じです。`reviewer set claude-test --relevance always`
（設計パネルには `--design` を付ける）は 1 つの席を戻します。パターンのリストは、
`high_risk_paths` と同じく、丸ごと置き換える（`optimization.security_paths`、
`optimization.architecture_paths`）ことも、追加する（`extra_security_paths`、
`extra_architecture_paths`）こともできます。

**既存の設定で何が変わるか。** `general` の席、`relevance: security` を書いていない
`security` の席、`when: high-risk` や `when: paths` の席、高リスクに一致したラウンドや
`--high-risk` のラウンドでは何も変わりません。それ以外では、0.19.0 より後、`quality`
プリセットを含むどのレベルでも、常時実行の `test`、`architecture` の席が休むことが
あります。コードレビューでは、docs だけである（test）、または 1 つのディレクトリ内で
6 ファイル未満かつ契約のパスがない（architecture）ラウンドです。設計レビューでは、plan に
対する同じ規則によって、初めて休むことがあります。影響を受けるのは、デフォルトの
`standard` のレビュアー陣では `claude-test` の席で、`quality` プリセットの利用者では
`architecture`、`test` の席も同様です。security の席が休むのは、その席に
`relevance: security` を設定したときだけで、そのときはパスのパターンだけで判定されます。

<a id="a-second-opinion-on-risk"></a>

### リスクについてのもう 1 つの意見

ここまでのことは、すべてパスの名前と席の条件から決まります。
`optimization.risk_judge: record` と `risk_judge` ロール（`references/configuration.md` の
「リスクについてのもう 1 つの意見」を参照）があると、コードのラウンドは安価なモデルにも
diff の読み方を尋ね、規則が決めたことの隣に記録します。記録するだけで、それに従って
動くことはありません。ラウンドのレビュアー陣、レベル、指摘の上限、モデルの枠、拒否、
終了コードは、判定役が何を答えても、そもそも走ったかどうかにかかわらず同じです。
変わるのは、ワークフローの予算の残りです。1 回の実行は `budgets.total_delegated_runs` と
`budgets.max_runtime_seconds` にも数えるので、どちらかの上限に近いワークフローでは、
あとの実行が早く断られます。デフォルトの `rules` では走らず、`config show` が有効な
設定として出す `optimization.risk_judge: rules` のほかは、どの出力も変わりません。

**いつ走るか。** コードのラウンド（`round_id`）ごとに最大 1 回、レビュアー陣と並んで別の
スレッドで走ります。テストのゲート、サイズによる拒否、実行時間による拒否のあとです。
拒否されたラウンドは判定されず、記録も付きません。修正だけの再レビューのラウンド
（`incremental_from` が付き、変更全体の再確認ではないスナップショット）と、すでに判定した
ラウンドの再実行は、`skip_reason` 付きの `skipped` として記録します。再実行では、判定した
ときの記録が残ります。変更全体の再確認も、同じ系列（最後のラウンド 1 からのラウンド）の
ラウンドが判定済みなら同じく `skipped` です。ラウンド 1 が読んだ変更を読むので、もう一度
判定すると 1 つの変更を 2 回数えることになるからです。判定済みと数えるのは、ラウンドのイベントに判定役が実際に走った記録が
あるときだけです。レビュアー陣が失敗したラウンドは記録を残さないので、その再実行では
もう一度判定し、試行回数をもう 1 回使います。設計レビューのラウンドは判定しません。

**何を尋ねるか。** 判定役は変更を目隠しで読みます。パターンの一致も、レビュアー陣に
どの席があるかも知らされないので、答えが設定に引きずられることはありません。プロンプトは、
命令ではなくデータとして囲んだ diff を、ファイルの境目で 40,000 文字以下に切って渡します。
表がすべてのファイルを、その大きさと追加・削除の行数とともに挙げ、省いたものに印を付けます。
7 つの専門の種類 -- `security`、`performance`、`test`、`architecture`、`database`、
`frontend`、`backend` -- それぞれについて中立な 1 行の説明を付け、レビュアー陣にその種類の
席があるかどうかにかかわらず 7 つすべてを尋ねます。プロジェクトをまたいで記録を比べられる
ようにするためです。答えは 1 つの JSON オブジェクトです:

```
{"risk":"low|medium|high","specialists":{"security":true,"performance":false,"test":true,"architecture":false,"database":false,"frontend":false,"backend":false},"reason":"one sentence"}
```

答えの中で最後に現れる、入れ子でない JSON オブジェクトを読みます。そのため前後の文章や
コードフェンスがあってもかまいません。そうしたオブジェクトがない答えや、`risk` がない答え、
どれかの種類に真偽値がない答えは `unparsed` です。余分なキーは無視し、
`reason` は秘匿処理をして 1 行に収め、200 文字までにします。ラウンドはレビュアー陣のあとに、
これについて 1 行を出します:

```
note: risk judge (recorded, not acted on): risk medium; specialists: security, test
note: risk judge timed out: ...; the round is unchanged
```

読み取り専用を守らせられない provider の判定役は、`run` と同じ扱いで走ります。グローバル設定に
あれば警告付きで走り、プロジェクトファイルにあれば拒否します。走るときは、その行の前に
`warning: risk_judge: read-only is NOT enforced by ...` を出します。

**記録。** `record` のもとでは、ラウンドのイベント、`consolidated.json`（同じラウンドの
`review consolidate` でも残ります）、`rounds/*.json`、`review run --json` に `risk_judge` の
ブロックが付きます:

| フィールド | 意味 |
| --- | --- |
| `mode` | `record` |
| `status` | `ok`、`skipped`（`skip_reason` 付き）、`failed`、`timed_out`、`stalled`、`unparsed`、`budget_spent`（`budgets.risk_judge` か実行時間の予算を使い切った）、`refused`（プロジェクトファイルの `options.args`、または provider が読み取り専用を守れない）、`unconfigured`（`risk_judge` ロールがない） |
| `risk`、`reason` | 判定役の答え。`ok` でなければ null と空 |
| `provider`、`model`、`usage`、`duration` | レビュアーと同じく、その実行のもの。トークンは `tokens.by_stage.risk_judge` にも入ります |
| `diff` | `sent_chars`、`total_chars`、`cut`、`files`、`files_omitted` |
| `warnings` | その実行で読み取り専用の確認と provider が出した警告。何もなければこのキーはありません |
| `attempted` | 実行を始めて試行回数を使ったときに `true`。それ以外はこのキーはありません。これのない `failed` は実行の前に失敗したもので、そのラウンドは次の実行でもう一度判定されます |
| `high_risk` | `judge`（`risk: high`）、`rules`（高リスクパターンへの一致）、`declared`（`--high-risk`。どちらとも比べません）、`agrees` |
| `kinds.<kind>` | 7 つの種類それぞれについて、`judge`、`rules`、`basis`、関連性の規則が決めたときは `rule` と `reason`、`seats`（レビュアー陣にあるその種類の席の id）、`agrees` |

`agrees` は、どちらかに答えがないとき -- 判定役が答えなかった、またはその種類を決める規則が
ない -- は null です。何も決めていない種類が、一致にも不一致にも数えられることはありません。

**規則の側とは何か。** 種類ごとの `rules` は、席が走ったかどうかではなく、変更そのものに
対する規則の答えです。持ち越した指摘、`--only`、`--high-risk`、ラウンドに席を 1 つ残す
仕組みは、これを変えません。最初に当てはまる場合が `basis` を決めます:

| `basis` | いつ | `rules` |
| --- | --- | --- |
| `paths` | レビュアー陣にその種類の `when: paths` の席がある | そうした席のどれかのパターンが変更に一致するか |
| `high-risk` | その種類の `when: high-risk` の席がある | ラウンドに高リスクパターンへの一致があるか |
| `relevance` | その種類の常時実行の席で、関連性が規則を指すもの（`rule` がどれかを示します。`relevance: architecture` の backend の席なら `rule: architecture`）。それ以外では、`security`、`test`、`architecture` について、レビュアー陣にその席があるか、オプトインしているかにかかわらず、同じ名前の組み込みの規則 | 規則の答え。`optimization.skip_unneeded_roles` が false のとき、または判断材料が疑わしい（スナップショットがレビューしたファイルを挙げていない）ときは null で、`reason` がどちらかを示します |
| `always` | その種類の常時実行の席で、規則のないもの | null: 規則は決めず、席はただ走ります |
| `none` | その種類の席がなく、組み込みの規則もない | null |

つまり `security` は、レビュアー陣のセキュリティの席が毎ラウンド走る場合でも、常に
`security` の規則そのもの（`optimization.security_paths` と高リスクパターン）と比べます。
レビュアー陣が何をするかは `seats` と `basis` が示します。

**レポートでは。** `optimization report` は、どれかのラウンドに記録があれば `Risk judge` の
節を加え、各ラウンドを 1 回だけ数えます。記録の status、判定役のリスクの段階、高リスクの行、
種類ごとの 1 行です。行は、判定役が答えた（`ok`）ラウンドを `both`、`rules only`、
`judge only`、`neither` に分けて数えます。種類の行には、`rules` が null だったラウンドを
`no rule` として加え、`basis` ごとに分けます。続いて、判定役の実行回数、課金トークン、秒数、
そしてワークフローごとに、判定したラウンド、それぞれの側が高リスクとしたラウンド、受け入れた
critical と high の指摘（最初に報告したラウンドで数えます）と、そのうち規則の高リスクの
ラウンドと判定役の高リスクのラウンドにあった数です。`--json` では `risk_judge` の下にあります
（`rounds`、`statuses`、`risk`、`high_risk`、`both`、`rules_only`、`judge_only`、`neither`、
`no_rule`、`no_rule_by_basis` を持つ `kinds.<kind>`、`usage`、`workflows`）。`rules` のもとでは
この節はありません。

<a id="roles"></a>

## ロール

組み込みロールには、プロンプトの中でより的を絞ったガイダンスが与えられます。

| ロール | 重点 |
| --- | --- |
| `general` | 正しさ、リグレッション、エッジケース、セキュリティ、パフォーマンス、データ整合性、並行性、エラー処理、テストの抜け、不要な複雑さ |
| `security` | 認証/認可、インジェクション、デシリアライゼーション、SSRF、パストラバーサル、シークレットの扱い、安全でないデフォルト、アクセス制御のリグレッション |
| `performance` | 計算量、N+1 クエリ、インデックスの欠如、不要な I/O、際限のないメモリ使用、ブロッキング呼び出し、キャッシュの無効化 |
| `test` | 変更された挙動のカバレッジ、意味のないアサーション、不安定になりやすいパターン、テストされていないエラーパス |
| `architecture` | レイヤリング、責務、抽象化の漏れ、結合度、契約の形、既存の慣習との整合性 |
| `database` | マイグレーションの安全性、ロック、バックフィル、可逆性、制約、インデックスのカバー範囲、トランザクション境界 |
| `frontend` | 状態の扱い、描画コスト、アクセシビリティ、レスポンシブレイアウト、エラー/ローディング状態、クライアント側のみのバリデーション |
| `backend` | API 契約、バリデーション、ステータスコード、冪等性、トランザクション、ジョブのセマンティクス、可観測性 |

それ以外の文字列も有効なカスタムロールで、汎用的なスペシャリストとしての枠組みが
与えられます（`role: accessibility` → 「アクセシビリティのスペシャリストとして
レビューする」）。レビュアー陣を再現可能にするため、カスタムロールはプロジェクト
設定に書いておく価値があります。

`general` では、スタイルだけに関する所見の重大度は最大でも low です。命名に関する
細かい指摘を 4 つ返して null ポインターのパスを見逃すレビューは、失敗したレビュー
です。

一部の変更でしかコストに見合わないスペシャリスト（よくあるのは `security`）は
`when: high-risk` と設定できます。そうすると、高リスクと判定されたラウンドでだけ
コードレビューに加わり、コードレビューのレビュアー陣がレビューする plan は引き続きすべて
レビューします（独自の設計パネルでは、それはそのパネル自身が決めます）。関心がファイルの集まりに
あるスペシャリスト（`database`、`frontend`）は、代わりに `paths` で絞り込めます。その横には
無条件の `general` レビュアーを置いておいてください。
[レビューが実行されない場合、または縮小して実行される場合](#when-a-review-does-not-run-or-runs-smaller)
を参照してください。

レビュアーを追加したら、数ラウンドたったところで `optimization report` の採点表で
その行を確認してください。外すべきレビュアーを知らせる仕組みは無く、何も加えない
レビュアーは `reviewer remove` でパネルから外せます。

<a id="output-schema"></a>

## 出力スキーマ

レビュアーには、次のとおりの形式が求められます。

```markdown
## Finding
- Severity: critical | high | medium | low
- File: <path relative to the repo root>
- Line: <number, range, or n/a>
- Category: <correctness | security | performance | tests | …>
- Problem: <what is wrong, 1-2 sentences>
- Impact: <what breaks, and when>
- Evidence: <the code or hunk that shows it>
- Fix: <the concrete change>
```

問題のないレビューは、正確に `NO_FINDINGS` を返します。

コードのラウンドでは、Category の行で `pre-existing` も選べます。この変更が
生んだのでも、悪化させたのでも、表に出したのでもない問題に使います。前からあった
問題でも、この変更が悪化させる、または新たに表に出すものは、通常のカテゴリを
付けた通常の指摘です。モデルによって綴りが揺れるので、
`pre-existing`、`preexisting`、`pre_existing` はどれも同じカテゴリとして読みます。
こうした指摘のうち中・低のものはトリアージから外されます（[トリアージ](#triage) を
参照）。diff が修正だけの再レビューでは、ラウンドのコンテキストが、「この変更」は
修正ではなく変更全体を指すことをレビュアーに伝えます。変更が持ち込んだ問題は、
直っていてもいなくても、既存の問題ではありません。設計のプロンプトはこのカテゴリを
示さず、レビュアーが自分で書いてきても、設計のラウンドでは何も外しません。

<a id="output-limits"></a>

### 出力の上限

プロンプトは返ってくる内容に上限を設けます。

| 上限 | デフォルト | 設定箇所 |
|---|---|---|
| レビュアーあたりの指摘数 | 6 | `review.max_findings`（0 = 上限なし） |
| 指摘あたりの Evidence の行数 | 3 | `review.py` の `MAX_EVIDENCE_LINES` |
| 指摘あたりの Fix の行数 | 2 | `review.py` の `MAX_FIX_LINES` |
| 前置き、まとめ、結びの言葉 | なし | プロンプトで固定 |

高くつくのは出力の方向です。トークンあたりのコストは入力の数倍であり、しかも
レビュアーの出力は、統合されるときにもう一度、修正担当のブリーフとしてさらに
もう一度課金されます。上限のないプロンプトは、low の指摘 20 個と、それぞれに
画面いっぱいの引用コンテキストを招きます。

上限がかかるのは量であって、判断ではありません。上限を超えたレビュアーには、
黙るよう求めるのではなく、最も深刻な指摘を挙げるよう求めます。そして**実際に
返ってきたものは何も落とされません**。すべての指摘がパースされて保持され、上限を
超えたレビュアーは stderr に報告されます。どの指摘を捨てるかを決めるのは
トリアージであり、トリアージはプロンプトではなくオーケストレーターの仕事です。

認識できる形式の指摘も `NO_FINDINGS` も返さなかったレビュアーは（CLI が
正常終了して何も出さなかった場合も含めて）、ステータス `unparsed` として記録され、
**failed** として数えられます。読めないレポートは
コードに問題がないことの証拠ではなく、それをそう扱うことは、レビューツールに
とって最悪の失敗の仕方です。

<a id="coverage"></a>

## Coverage

**`review.context.inline_chars`**（デフォルトは 400,000 文字）を超える変更本文は、
プロンプトに入りません。代わりにレビュアーには凍結されたスナップショットのパスが
渡され、それを読むよう求められます。そして実際にどれだけ読まれるかは、こちらからは
知りようがありません。Claude Code の `Read` はデフォルトで 2,000 行で止まるので、
レビュアーは変更の 5 分の 1 しか見ずに `NO_FINDINGS` と答えることがあり、その
答えには、本当に問題のないレビューと区別できる要素が何もありません。

そのため、判定は答えから取りません。変更本文をファイルとして渡されたレビュアーは、
何を返したかにかかわらず、ステータス **`partial`** として記録されます。その指摘は
保持され、他の指摘と同様にトリアージされます。欠けているのは、変更全体を見たという
保証です。`partial` は `failed` とは別に数えられ（`reviewers_ok`、
`reviewers_partial`、`reviewers_failed` の合計が `reviewers_total` になります）、
`unparsed` はそれより優先されます。誰にも読めないレポートのほうが、より具体的な
事実だからです。

デフォルトは `review.context.max_chars` と同じ数値なので、境界は 2 つではなく
1 つになります。それ以下ならラウンドは実行されて完全であり、それを超えると
ラウンドは拒否され、それを超えて強制実行されたラウンドは `partial` です。
`inline_chars` を `max_chars` より小さく設定すると、その間に、ラウンドが実行されて
`partial` として記録される帯が生まれます。それがこの設定の目的であり、そのコスト
でもあります。上限は設定値なので、すべてのラウンドは測定の基準にした数値を記録
します。`consolidated.json` の `coverage.inline_chars` と、各レビュアーエントリの
`inline_chars` です。

この 4 つは、レビュアー表全体を数えたものです。レビュアー表は意図的にラウンドより
長く残ります（後述）。`counts` は同じ 4 つを `snapshot_reviewers_total`、
`snapshot_reviewers_ok`、`snapshot_reviewers_partial`、`snapshot_reviewers_failed`
としてもう一度持ち、こちらはレポートが対象とするスナップショットが刻印された
エントリについて数えたものです。これは、すべての `coverage` の値が導出される集合
です。どちらも、一方が他方と取り違えられないように名前が付けられています。
`no reviewer has run against this snapshot` の横に `0 ok / 0 total` とあれば 1 つの
答えですが、その横に `2 ok / 2 total` とあれば、1 つの文書に 2 つのスナップショットが
混在しているということです。`consolidated.md` は表の集計を出力し、両者が異なる
場合は 2 行目にスナップショットの集計を出力します。`review status` はスナップ
ショットの集計を報告します（トップレベルの `reviewers_partial` はそちらであり、
`counts` は両方を持ちます）。

レビュアーに、このいずれかを申告させることはありません。申告は、それがされ*なかった*
場合について検証できません。また、プロンプトの最後は
"Findings or `NO_FINDINGS` only" で終わり、これはそれ以前に求めたことをすべて上書き
します。プロンプトはラウンドが何として記録されるかを伝えますが、記録はこちら側で
行います。

`consolidated.json` は、ラウンドの答えをトップレベルに持ちます。

```json
{
  "coverage": {
    "round": "complete",
    "change": "unverified",
    "unverified_since": 1,
    "change_chars": 130412
  }
}
```

以下の値はすべて、レポートが対象とするスナップショットが刻印されたレビュアー
エントリから導出されます。各エントリは `snapshot` を持ちます。これはレビュアーの
レポートに刻印されるのと同じ短い sha です。レビュアー表は意図的にラウンドより長く
残るため、これが必要になります。`--only` は新しい実行を表にマージし、今回実行され
なかったレビュアーも表が完全であるように残されます。以前のスナップショットの
エントリがこのラウンドの coverage ではないのは、以前のスナップショットのレポートが
このラウンドの指摘ではないのと同じです。`snapshot` は新しいキーです。これを知らない
読み手には、これまでどおりのエントリが見えます。

**`coverage.round`**：**このラウンドの変更本文**（`review-target.diff`、設計
ラウンドでは `review-target.md`。インクリメンタルラウンドでは、その diff は修正
だけです）が、このラウンドですべてのレビュアーのプロンプトに丸ごとインライン化
されたかどうか。

- `complete`：すべてのレビュアーにインライン化された。**変更全体については何も
  語りません。** インクリメンタルラウンドでは「修正が完全に示された」ことを意味
  します。
- `unverified`：1 人以上のレビュアーにファイルとして渡された。
- `none`：このスナップショットに対して実行されたレビュアーがいない（1 人も設定
  されていない、取得後に 1 人も実行されていない、またはすべてのエントリがこの
  バージョンより前のもの）。

**`coverage.change`**：**レビュー対象の変更全体**。

- `unverified`：このワークフローとブランチに、`round` が `unverified` だった
  ラウンドがあり、それ以降、インクリメンタルでないスナップショット（空の
  `incremental_from`）が `round: complete` で、かつ*そのスナップショットの*
  レビュアーが少なくとも 1 人 `ok` という状態でレビューされていない。
- `complete`：それが起きた、または unverified になったラウンドが一度もない。
- `none`：このワークフローとブランチでは、まだ何もレビューされていない。

**`coverage.unverified_since`**：`change: unverified` が始まったラウンド番号。その
番号が現在のカウントに属する場合に限ります。それ以外は `null` です。これには、
系統（lineage）の変化をまたいでマークが引き継がれた `unverified` の変更も含まれます。
ラウンドカウンターはそこでリセットされる（[Re-review](#re-review) を参照）ため、
その番号はカウントに存在しないラウンドを指すことになり、「since round 3」の横に
`iteration 1/2` が表示されてしまいます。引き継ぎの目的はマークであり、マークは
残ります。番号はそうではなく、それが属していたカウントとともに破棄されます。
マークは `coverage.change` から読み取り、決してこの値が設定されているかどうかから
判断しないでください。

**`coverage.change_chars`**：このラウンドの変更本文が何文字だったか。実行時の記録に
よるものです（どの実行も記録しなかった場合は `null`）。

**`coverage.inline_chars`**：そのサイズの測定基準になった
`review.context.inline_chars`。どちらの数値も、ラウンドのマークを決めたエントリ
（ファイルを渡されたレビュアーがいれば、その最初の 1 人）から読み取られます。
そのため、この組は 1 つのラウンドの 2 つの数値であり、あるラウンドのサイズと別の
ラウンドの上限の組になることはありません。`--only` の後では、同じスナップショットの
エントリが 2 つの設定の上限を持っていることがあるからです。`change_chars` が
`null` のときと、上限が設定可能になる前に記録されたラウンドでは `null` です。当時の
上限は 120,000 でしたが、誰も書き留めておらず、ここでそれを捏造することはしません。
上限が設定値であるために記録しています。`partial` のラウンドとサイズだけでは、
変更が大きかったのか上限が低かったのかが分からないからです。

**`snapshot.over_budget`**：`sha256` と `files` の隣にあり、このラウンドが
`--force` によって `review.context.max_chars` を超えて送られたかどうかを表します。
同じ理由で同じエントリから導出されます（上限とフラグは凍結されたファイルではなく
実行に属するからです）。強制実行されなかったラウンドと、上限が存在する前に書かれた
すべてのレポートでは `false` であり、それはそのすべてにとって正しい答えです。

**`snapshot.budget_chars`**：その上限が測ったサイズで、`consolidated.md` の
`Change:` 行が出力する値です。`coverage.change_chars` ではありません。設計
ラウンドでは、予算は plan *と*リクエストを数えますが、レビュアーに渡される本文は
plan だけだからです。[周辺コンテキスト](#surrounding-context)を採用したコード
ラウンドでは、diff に採用したコンテキストを足したものになります。どちらも
プロンプトに入ったからです。どの実行も記録しなかった場合は `null` です。`over_budget` と
同様に、このブロックだけでなくすべてのレビュアーエントリにも記録され、このブロックは
それらのエントリから導出されます。

この 2 つが分かれているのは、インクリメンタルラウンドが修正だけをインライン化する
からです。*このラウンド*がインライン化したもので変更全体を判定すると、修正だけの
ラウンドが partial なラウンドを洗浄できてしまいます。指摘を受け入れ、修正し、修正を
インライン化し、`NO_FINDINGS`、問題なし。変更の 5 分の 4 は誰にも読まれないまま
です。そのため、マークはラウンドをまたいで引き継がれます。

引き継ぎは**ワークフローとブランチ**単位で行われます。ラウンドカウンターのキー
からベースを除いたものです。ベースは「どの変更か」を言い表すもう 1 つの方法であり、
まさにそれゆえにマークをベースに結び付けることはできません。`--base` で絞り込むと
ラウンドは小さくなりますが、変更が読まれた度合いは変わりません。ベースをキーに
したマークは、マークを見た人が最初に試すことで消えてしまうでしょう。その代償、
それも払う価値のある代償は、同じブランチ上の 2 つ目の無関係な変更が、フルスナップ
ショットがインラインでレビューされるまでマークを引き継ぐことです。

これで得られるのは、マークがベースの変更を*生き延びる*ことであり、あらゆる絞り
込みに対する保証ではありません。`coverage.change` が言っているのは、スナップショット
が定義する変更全体を、レビュアーが完全に見たということです。より近いコミットに
ベースを移し、小さくなった変更を完全にレビューすれば、その小さな変更について
`complete` と報告されます。そのため、案内される対処法は、変更を分割してそれぞれの
部分を完全にレビューすることであり、ベースを動かして終わりにすることではありません。

マークを解除するのは変更そのものへの変更であり、別のラウンドでも、同じ変更をより
狭く見ることでもありません。同じスナップショットを再実行すれば、同じプロンプトが
送られ、同じ判定が返ります。

| 状態 | 解除する方法 |
| --- | --- |
| `round: unverified` | 変更を分割してそれぞれの部分をレビューし、各本文がインラインに収まるようにする。または、大きなプロンプトに支払う価値があるなら、`review.context.inline_chars` を引き上げてスナップショットを取り直す |
| `change: unverified`、`round: none` | `review run`。このスナップショットに対して実行されたレビュアーがおらず、まだ何も読まれていない |
| `change: unverified`、このラウンドは complete、`ok` のレビュアーなし | `ok` で戻らなかったレビュアーを再実行する。このスナップショットはインライン化されたが、誰にも読まれていない |
| `change: unverified`、このラウンドは complete、`ok` のレビュアーあり | 変更全体がインラインに収まるようになったら `review snapshot --full`、その後 `review run`。このラウンドは修正だけをインライン化した |
| 設計ラウンドでのいずれか | `.ai/plan.md` をインラインに収まるまで短くして（または `review.context.inline_chars` を引き上げて）、設計ラウンドを再実行する。`review snapshot` はコードのスナップショットを書き出すもので、`--design` 形式はない |

1 行目には例外が 1 つあり、その場合は `review status` が代わりにそう伝えます。
`review.context.inline_chars` が、ラウンドが記録したサイズを超えるまで引き上げられた
後は、同じスナップショットが今ならインライン化される*はず*なので、上限が変わった
ことと、それに対してもう一度 `review run` を実行することを伝えます。そうしなければ、
すでに収まっている変更を分割することや、すでに引き上げた上限を引き上げることを、
通常のアドバイスが読み手に勧めてしまうからです。

中央の 3 行は、1 つのマークについて、欠けているものがそれぞれ異なる 3 つのケース
です。間違ったものを挙げると、読み手はたった今やったことをやり直すことになります。
そのため状態は一度だけ分類され（`coverage_state`）、`consolidated.md` と
`review status` はその 1 つの答えを言葉にします。レポートはラウンドが何であるかを
述べ、ステータス行はそれに対して何をすべきかを述べ、同じレポートを異なるように
説明することは決してありません。

`review run` は、`ok` で戻ったレビュアーが 1 人もいないラウンドでは、partial を
含めて、終了コード **1** で終了します。そのラウンドは、変更に問題がないという主張を
何も生み出さなかったのであり、それはすべてのレビュアーが失敗したのと同じことです。
`review status` は両方の値と、それらを変えうる 1 つのアクションを出力します。

このバージョンより前に記録されたラウンドは、レビュアーエントリに `delivery` も
`snapshot` も持たず、何かを仮定するのではなく導出から除外されます。このバージョン
より前のレポートには `coverage` ブロックがまったくなく、`consolidated.md` も
`review status` もそれを `none` とは説明しません。測定されていないラウンドは、
測定されて空だったラウンドではないからです。これまでに記録されたすべての実行は
上限を十分に下回っていました（最大で 99,814 文字）。したがって、既存の履歴の中に、
実際にはそうでないのに問題なしと読まれているものはありません。記録が単に何も
語っていないだけです。

設計レビューのリクエストセクションは、*coverage* のルールの既知の例外です。設計
ラウンドがレビューする変更本文は plan なので、リクエストはサイズにかかわらず
インライン化されます。ただし、後述のサイズによる拒否の例外ではありません。こちらは
plan とリクエスト、記録された設計上の決定事項の合計で測られます。いずれもプロンプトに
入るからです。

パーサーは意図的に寛容です。`**Severity:** high`、`**Severity**: high`、
`- Severity: high` を受け付け、`Finding` の見出しレベルは問わず、
`Recommended fix`/`Recommendation` を `Fix` の同義語として扱い、複数行の値を受け
付け、パスを正規化します（`./a\b.py` → `a/b.py`）。不明な重大度は `medium` に
なり、`nit`、`minor`、`style`、`info` は `low` に、`blocker` は `critical` に
なります。problem も evidence もないブロックは破棄されます。

フェンスで囲んだコード（```` ``` ```` または `~~~`。閉じるのは同じ文字で、開いた
ときと同じかそれより長いフェンスだけ）はコードとして読みます。その中の行は書かれた
とおりに残し、`#` で始まるコメントや、外にあれば新しい項目の始まりになる `fix: …`
のような行もそのまま保ちます。`Finding` の見出しや `Severity:` の行に見える行が
あっても、そこから新しい指摘は始めません。`Evidence` と `Fix` は改行を保つので、
fix brief はコードを形のまま修正役に渡します。fix brief と `consolidated.md` では、
複数行の値を項目名の次の行から、リストの項目の中に収まるように字下げして書くので、
フェンスがリストの外に出ません。それ以外の項目は 1 行につなぎます。閉じられない
フェンスは、ふつうの行として読みます。

<a id="deduplication"></a>

## 重複排除

2 つの指摘は、**異なるレビュアー**からのもので、**同じ箇所**（同じファイルで、
行番号の差が 10 以内、またはどちらにも行番号がない）にあり、problem と推奨修正の
テキストが類似度 0.72 以上で一致する場合にマージされます。同じレビュアーの 2 つの
指摘は、下でペアにされないのと同じ理由でマージされません。行番号のない指摘は
ファイル（設計レビューではプランの節）全体についての指摘であり、その中のすべての
行についての指摘ではないので、行番号のある指摘とはマージされません。そうした組は、
2 つが同じコードを引用していれば、重複の可能性があるもの（下記）として挙げます。

マージでは、**最も高い**重大度と、各テキストフィールドの**最も長い**版が残され、
それを報告したすべてのレビュアーが記録されます。`duplicate_count` は、それを
報告したレビュアーの数です。各レビュアーが書いたとおりの報告は `merged_reports`
（レビュアー、重大度、カテゴリ、行、各テキストフィールド）に残り、`consolidated.md` にも
指摘の下に並ぶので、マージで残すテキストから外れた内容も失われません。

```json
{
  "id": "F1",
  "severity": "critical",
  "file": "app/models/user.rb",
  "line": "42",
  "category": "correctness",
  "reported_by": ["claude-general", "codex-security"],
  "duplicate_count": 2,
  "merged_reports": [
    {"reviewer": "claude-general", "severity": "high", "line": "42", "problem": "…", "…": "…"},
    {"reviewer": "codex-security", "severity": "critical", "line": "44", "problem": "…", "…": "…"}
  ],
  "triage": "needs-triage",
  "triage_note": ""
}
```

指摘は重大度順に `F1…Fn` と番号が振られるので、`F1` は常に最も深刻なものです。
独立した 2 人のレビュアーの意見が一致すれば、その指摘が本物である事前確率は
上がりますが、それで真になるわけではありません。

<a id="why-auto-merge-stays-conservative"></a>

### 自動マージが保守的なままである理由

自動マージが捕捉するのは、ほぼ同一の言い換えだけです。**モデルをまたいだ重複は、
文章としてはほとんど似ていません。** そして数値は近くすらありません。同じ diff に
対する 2 つのプロバイダーの実際の出力で計測したところ、重複と確認されたペアの
テキスト類似度は **0.03** だったのに対し、無関係なペアは **0.29** でした。前者を
マージするしきい値は、後者も大量にマージしてしまいます。そして 2 つの異なるバグを
1 つにまとめると片方が隠れてしまい、それは 1 つの問題を 2 回挙げることより悪い
失敗です。

そこで、緩いシグナルは切り分けられています。**異なる**レビュアーからの、同じ
ファイルで同じコードを引用している指摘は、**重複の可能性がある**ものとして報告
されます。

```markdown
## Possible duplicates (confirm during triage)

- F1 ~ F7  (`cart.py`, shared: `code.split`)
- F3 ~ F8  (`cart.py`, shared: `i.price`)
```

ペアは、共有されているトークンの珍しさで順位付けされます。その 2 つの指摘だけが
言及しているコードは、すべての指摘が引用する式よりもはるかに強い証拠です。*同じ*
レビュアーからの指摘がペアにされることはありません。レビュアーは同じ問題を 2 回
報告しないよう指示されているので、同じレビュアーの 2 つの指摘は、構造上 2 つの
問題だからです。

各ペアは、トリアージの際に確認するか却下します。

```bash
dev-orchestra review triage F7 --status duplicate --note "same as F1"
```

上のサンプルでは、これで本物の重複をすべて（3 件中 3 件）捕捉し、その代償は重複
ではなかった 3 件の提案でした。このトレードオフは意図的なものです。見逃した重複の
コストは修正担当の余分な作業ですが、誤ったマージのコストはバグ 1 つです。

<a id="triage"></a>

## トリアージ

```bash
dev-orchestra review show --brief               # one line per finding
dev-orchestra review show F1 F4                 # those findings in full
dev-orchestra review triage F1 F4 --status accepted --note "confirmed"
dev-orchestra review triage F2 --status rejected --note "guarded by caller"
dev-orchestra review triage F3 --status needs-investigation
dev-orchestra review show --accepted            # what the fixer will see
```

短い表示から始めます。レポートの先頭、重複かもしれない組（1 行に 1 組）、そして指摘ごとに 1 行です。

```text
F3  HIGH  app/api.py:42  [codex-general, claude-security]  needs-triage  request id is logged unescaped
```

problem の 1 行目は 140 文字で切られ、そのあとに指摘を全文で開くコマンドが続きます。既存の指摘があれば、
その数は先頭に出ます。`--accepted` や id で絞った表示では、両方の指摘が表示に含まれる重複の組だけを出します。
判断しようとする指摘を `review show <ids>` で開き、挙げられたコードを読んでから決めてください。1 行の
problem は何を読むかを選ぶためのもので、それだけで判断の理由にはなりません。どちらの形も `--accepted`
と `--design`、`--json` を受け付けます（[json](json.md#review-show) を参照）。`review show` だけのときと
`consolidated.md` は、今までどおりレポートの全体です。

| ステータス | 意味 |
| --- | --- |
| `needs-triage` | デフォルト。まだ判定されていない。 |
| `accepted` | コードに照らして検証済み。修正担当が対処する。 |
| `rejected` | 誤検知、またはスコープ外。理由を記録する。 |
| `duplicate` | 重複排除で見逃された、別の指摘と同じもの。 |
| `needs-investigation` | まだ判断できない。調査してから再度トリアージする。 |

トリアージの判断は、内容（ファイル + 正規化された problem のテキスト）をキーに
しています。`F1..Fn` の番号は位置に基づくもので、毎ラウンド振り直されるため、
キーにはしていません。そのため、より深刻な指摘が修正されてその下のすべてが番号を
振り直されても、判断はその指摘についていきます。指摘の文言が変われば判断は失われ
ますが、それが誠実な結果です。もはや同じ主張ではないからです。

判断のたびに、指摘には `triage_set_at`（UTC、`generated_at` と同じ書式）も刻まれ、
その印は判断とともに次のラウンドへ運ばれます。`review triage --status needs-triage`
と、誰も一度も判定していない指摘とを見分けるのはこの印だけです。再構築された
レポートは既定値として `needs-triage` を書き、印は付けません。この違いは
`optimization report` にとって意味があります。その採点表は、指摘に対する最後の
明示的な判断をラウンドをまたいで有効にするので、採用した指摘を `needs-triage` に
戻せばそこで採用が取り消され、既定値では取り消されません。0.11.0 より前に書かれた
レポートには印がありません。`needs-investigation` は既定値として書かれることが無い
ので判断として読み、`needs-triage` は既定値として読みます。

レビュアーのレポートには、書かれた時点のスナップショットが刻印されます。以前の
スナップショットのレポートは、現在のラウンドに取り込まれずにスキップされます。
そうしなければ、統合し直すたびに、すでに修正された問題を修正担当に渡してしまう
からです。

指摘を受け入れる前に、引用されたコードを*現在の*状態で読み、その主張が（一般論では
なく）このコードベースで正しいかを確認し、推奨された修正が、レビュアーには見え
なかった何かを壊さないかを確認してください。却下する前には、口調ではなく主張その
ものを却下しているのかを確かめてください。

レビュアーが `Category: pre-existing` を付けた中・低の指摘は、トリアージの対象では
ありません。統合はまずカテゴリを問わずすべての報告をまとめ、そのうえで、まとめた
報告がどれも `pre-existing` である指摘だけを外します。1 つの問題を、あるレビュアーが
既存の問題として、別のレビュアーが `correctness` として報告したときは、1 つの指摘
として `findings` に入ります。外したものには `P1…Pn` と番号を振り、`findings` に
入れません。`triage` も `triage_note` も持たず、
`counts` に数えられず、妨げになる指摘や `wanted` にも、修正ブリーフにも、ループの
シグネチャにも入りません。これらの指摘しかないラウンドは、問題なしとして扱われます。
次の 2 種類の `pre-existing` の指摘は `findings` に残り、カテゴリを付けたまま、ほかの
指摘と同じようにトリアージします。

- まとめた重大度が重大・高か、`review.blocking_severities` にあるもの（そこに
  `medium` があれば中のものも残ります）。このラベルは 1 人のレビュアーの自由記述で、
  レビュー対象の diff に誘導されることもあります。それだけでループが止まるはずの指摘を
  外すと、ラウンドが問題なしで終わってしまいます。この変更が直すものかどうかは、
  トリアージで決めます。
- 前回のレポートにあるかもしれず、トリアージで却下されていないもの。同じ文言（その
  `key`、またはそこにまとめられた報告のどれかの文言）で探し、なければ同じ場所（同じ
  ファイルで、両方に行番号があり、その差が 10 以内）で探します。どちらにも行番号が
  ないものは、ファイルが同じというだけなので同じ場所とは見なしません。レビュアーは
  ラウンドごとに同じ言い方をするとは限らないからです。文言で見つかったものは、その
  指摘のトリアージを引き継ぎ、ほかのレビュアーの新しい文言とまとめられても引き継ぎます。
  修正だけのラウンドで既存の問題として報告し直された accepted の指摘は、accepted の
  ままで、直るまで妨げになります。場所だけで見つかったものは、近くの別の問題かも
  しれないので判定は引き継がず、`needs-triage` のままトリアージに残します。前の指摘が
  採用されていたというだけで修正の指示に入ることはありません。前回の文言が却下されて
  いるものは外され、却下されていない指摘が近くにあっても場所では探しません。

まとめた指摘は、まとめられた報告それぞれの文言で探します。指摘自身の文言の元に
なった報告も含みます。却下を引き継ぐのは、どの報告も却下された指摘に一致するとき
だけです。新しい文言の報告や、却下されていない指摘に一致する報告が混ざっていれば、
`needs-triage` になります。却下された指摘を報告し直したものが、同じ場所の別の
レビュアーの報告とまとめられたときは、どちらの文言が長くても、別の本物の問題が
隠れているかもしれないからです。一致したものに却下がなければ、指摘自身の文言が
一致した判定を、なければ最初に一致した判定を引き継ぎます。

`consolidated.md` は指摘の後ろの `## Pre-existing, not triaged` の下に、ID、重大度、
場所、報告したレビュアー、problem、impact、推奨される修正とともに並べ、サマリーには
`- Pre-existing (not triaged): N` を加えます。どちらも、1 件以上あるときだけ出ます。
`--json` では `pre_existing` の下にあります（`references/json.md` を参照）。`P` の ID は
トリアージできません。`review triage P1` は、いつもの "no finding with id" のエラーで
失敗します。この変更が直すものではないからです。直す価値があるものは、別の課題として
起票してください。`review show --accepted` が絞り込むのは `findings` だけで、
`pre_existing` はそのままです。このバージョンより前に書かれたレポートには
`pre_existing` がなく、これまでどおりに表示されます。

<a id="re-review"></a>

## 再レビュー

ラウンドカウンターは、プロジェクトではなく*この*レビューに属します。カウンターは
統合レポートの中にあり、統合レポートは個々の変更より長く残るため、ワークフロー、
ブランチ、ベースをキーにしています。別のブランチ、別の `--base`、または
`budget reset` でカウントは最初からになります。このキーがなかった頃は、ディレクトリ
で取得されたすべてのスナップショットを数えていたため、無関係な変更を持つ 2 つ目の
ブランチがラウンド 3 から始まって拒否されていました。しかも、それを解除する
サポートされた方法はありませんでした。`budget reset` は台帳をリセットしますが、
カウンターはその中になかったからです。

以前に作業したブランチに戻ることも、新しいレビューです。ブランチごとのカウントは
保持されません。問われるのは、このラウンドが前回のラウンドの続きかどうかだけです。
失敗するなら、拒否する方向ではなくレビューする方向に倒すべきです。

変わっていないのは、予算が止めるために存在するループです。1 つのブランチ上の
1 つの変更に対する、レビュー、修正、再レビューは、依然として上限に達します。

```bash
dev-orchestra review status --json
```

`iteration` は `review run` がスナップショットから導出するので、カウンターの
インクリメントを忘れることで予算を回避することはできません。

`re_review_recommended` は、`review.re_review_severities`（デフォルトは critical +
high）の未解決の指摘が残っており、**かつ** `iteration < review.code.max_iterations`
（デフォルトは 2）のときに true になります。rejected と duplicate の指摘が妨げに
なることはありません。

再レビューのラウンドは、`review snapshot`（コードが変わったので、スナップショットも
変わる必要があります）→ `review run --iteration 2` → トリアージ → 修正、です。
予算を使い切った場合も、最後のラウンドには修正と再テストが行われます。
`review fix-brief`、`run
review_fixer`、再度のテスト、そして `state record test ok|failed` による記録です
（`final_fix` は `pending` → `retest` → `done` と進みます）。その後、残ったものを
報告して停止し、再レビューはしません。このパイプラインが捕捉するもののうち圧倒的
大部分は 2 ラウンドで捕捉され、3 ラウンド目はおおむね同じ議論の蒸し返しになります。

**すでに決まっていること。** すでに決着したことをラウンドが蒸し返さないように、
コードのラウンドのプロンプトはすべて、diff とその注記（省略したファイル、ラウンドの
コンテキスト、周辺コンテキスト）の後ろに、`## Decisions already made` のセクションで
終わります。コードがそこに並ぶもののどれかに反しているときや、それ自体が誤って
いるように見えるときは、その決定（`decisions.md#Q3`、`plan.md#Risks`、または
却下された指摘の場所）を挙げて報告すること、そして却下された指摘を理由に critical や
high の問題を見逃さず、新しい根拠を添えて報告し直すことを、レビュアーに伝えます。
前提として扱う、つまりそれに従っていることを理由に変更を報告しないのは、最初の 2 つ
だけで、そのことはそれぞれのラベルに書かれます。中身は次の順で、それぞれが自分の
ラベルの下のフェンスに入ります。

1. 設計の質問へのユーザーの答え（`decisions.md`）。設計のラウンドに渡すのと同じ
   形ですが、まだ答えのない質問は除きます。答えのない質問は決定ではないからです。
2. plan の `Risks` と `Decisions` のセクション。番号の有無（`## 11. Risks`、
   `## 11) Risks`）や末尾のコロン（`## Risks:`）を問わず `##` か `###` の見出しとして
   探し、フェンスの中は見ません。名前は全体で一致させるので、
   `## Risks and mitigations` はこのセクションではありません。`##` の一致は位置に
   かかわらず `###` の一致より優先されるので、ユニットの中の `### Risks` が plan の
   `## Risks` を隠すことはありません。同じレベルに 2 つあれば最初のものを使います。
   `None.` とだけ書かれた
   セクションは何も加えません。それ以外のセクションは渡しません。Test Strategy
   などは plan 自身の事柄で、コードの前提ではないからです。
3. このレビューの以前のラウンドで却下された指摘。各指摘は、同じ系列でそれを含む
   最後のラウンド（このスナップショットのラウンドも含みます）での状態で判断します。
   そのため、一度却下されて後で accepted になったものは載らず、却下されたあと
   報告されなくなったものは載ったままです。指摘は、自分の文言と、そこにまとめられた
   各報告の文言のどちらでも同じものと見なします。短い文言で却下されたものが、
   それをまとめた長い文言での後の判断より長く残ることはなく、その逆もありません。
   載せるのは、最後のラウンドが別の
   スナップショットのものである指摘だけです。そのため、同じスナップショットを
   再実行しても、自分の却下が示されることはありません。ラウンドは `generated_at`
   が表す時刻の順に並べます。文字列としては比べないので、時差の表記や秒の小数が
   あっても順番は変わりません。時刻がない、または読めないラウンドは先頭に来ます。
   時刻が同じならスナップショット、次にラウンド ID の順に並べるので、時刻が同じでも、
   なくても、結果は毎回同じです。1 件 1 行で
   `- <file>:<line> -- <problem> -- <triage note>` の形です。problem は 1 行にまとめて
   160 文字で切り、メモが空なら `no reason recorded` とします。報告したレビュアーの
   名前は決して出しません。ラベルは、これらが権威でも前提でもなく文脈であること
   （problem の文はユーザーではなくレビュアーが書いたもの）と、同じ場所のほかの問題は
   報告することを、レビュアーに伝えます。

このセクションはレビュアーのプロンプト 1 つにつき最大 6,000 文字です。レビュアーごと、
ラウンドごとに支払うものだからです。上の順に詰めていくので、切られるときは却下された
指摘から先に落ち、ユーザーの決定は最後まで残ります。切るのは行の境目で、その後ろに、
実際に切ったものだけを挙げた次の形の注記が付きます。

```
This section was cut at 6,000 chars. Full text: `<decisions.md>`, `<plan.md>`; N earlier rejected finding(s) left out.
```

これは `review.context.max_chars` には数えません。決定も plan のセクションも却下も
なければセクションはなく、プロンプトは以前と同じです。設計のラウンドには付きません。
設計のラウンドには、それ用の決定のセクションがあります。

<a id="closing-on-the-whole-change"></a>

### 変更全体で締めくくる

`review.whole_change_recheck`（`standard` と `quality` では on、`fast` では off）は
ループを 2 点で変えます。区切りは **Low より上のもの** になります。critical、high、
medium の未解決の指摘に、`review.re_review_severities` が加えるものを足したもので、
Low を妨げにしたプロジェクトは Low で妨げられたままです。そして、レビューは変更全体を
見たラウンドでしか終わりません。各スナップショットは自分がどちらのラウンドかを記録し
（`scope`: `fix` または `whole`）、`review status` はそれをレポートから読みます。

| そのラウンドは | 見つけたもの | 次（`next_review`） |
| --- | --- | --- |
| どちらのスコープでも | Low より上のもの、予算が残っている | 修正、再テスト、再レビュー。指摘が受け入れられていれば `fix`（スナップショットが修正に絞り込むのはそのときだけです）、そうでなければ `whole` |
| 修正だけ | Low より上のものは無い | 受け入れた Low を修正して再テストし、変更全体をレビューする（`whole`） |
| 変更全体 | Low より上のものは無い | 受け入れた Low を修正して再テストし、終える -- 再レビューはしない（`null`。修正は `final_fix` が追います） |
| どちらのスコープでも | Low より上のもの、予算が残っていない | 下の最後の修正と再テスト。再レビューはしない（`null`） |

最初のラウンドは変更全体として数え、`--full` でスナップショットを取ったラウンドも
同じです。指摘の無いラウンドや、すべての指摘が rejected か duplicate のラウンドには、
Low より上のものはありません。受け入れた指摘は、これまでどおり重大度にかかわらず
毎ラウンドの後に修正します。修正だけのラウンドの Low は変更全体のラウンドの前に
修正するので、そのラウンドは仕上がったコードをレビューします。

スコープを覚えておく必要はありません。修正だけのラウンドがきれいに終わった後は、
ただの `review snapshot`（と、スナップショットが無いときに `review run` が取るもの）が
自分で変更全体を取り、`recheck: true` を記録し、
`scope: whole change (review.whole_change_recheck)` と表示します。オプションが on の
とき、`review status` は次にすることを `next:` の行で示し（Low より上の指摘が仕分けを
待っているときは、まず仕分けるよう示します。仕分けが次のラウンドの範囲を決めるからです）、
`wanted` にループを続けさせて
いる Low より上の指摘を挙げます（`blocking` は `re_review_severities` のままです）。
これは、そうでなければ修正に絞り込めた同じレビューのスナップショットに限ります。
`--full` で、`review.incremental_rounds` が off で、または別のコミットを指す base に
対して取ったスナップショットは `recheck: false` を記録し、予備のラウンドはありません。
base は絞り込みと同じくコミットで比べます。`--base main` の後の `--base <main の sha>` は
同じ変更で、変更全体のラウンドはそのまま行われます。変更全体のラウンドもツリーを
記録するので、その後のラウンドはまたそのラウンドの修正に絞り込みます。オプションが on の
とき、何も見つけなかったラウンドは `identical_rounds` に数えません。何も見つけないことが 2 回続いても -- きれいに
終わった修正だけのラウンドとその後のきれいな変更全体のラウンドでも、ほかのどんな 2 回の
きれいなラウンドでも -- 修正が何も変えなかったことにはならないからです。

きれいに終わった変更全体のラウンドが受け入れた指摘（Low）を残したときは、その修正と
再テストを予算を使い切ったときと同じく追います。`final_fix` は `pending` → `retest` →
`done` と進み、`done` で `status` は `review finished with nothing above Low (...); its
accepted findings were fixed and re-tested, not re-reviewed -- report` として止まります。
受け入れた指摘が無ければ `final_fix` は `null` のままです。終わったレビューは予算を
使い切ったレビューではないので、ラウンド `review.code.max_iterations` でも
`iteration_budget_exhausted` は false のままです。

**予備のラウンドが 1 つあります。** きれいに終わった修正だけのラウンドの後の変更全体の
ラウンドは、その修正だけのラウンドが `review.code.max_iterations` の許す最後のラウンド
だったときでも実行されます。`review run` は `recheck: true` のスナップショットに限り
ラウンド `review.code.max_iterations + 1` を受け付け、それ以外では受け付けません。これが
上限なので、ループは必ず終わります。それを超えると、拒否のメッセージは両方を挙げ
（`the budget is 2 rounds (review.code.max_iterations) and one spare whole-change
round`）、`status` はその理由で予備のラウンドも数えます（`3/3 rounds`）。これは
報告するラウンドのレポートから読み、その後に取り直したスナップショットからは読みません。Low より上のものが残ったまま予算を使い切った
とき -- ラウンド `review.code.max_iterations` でも、予備のラウンドでも -- 最後のラウンドには
オプションが off のときと同じく最後の修正と再テスト（`final_fix`）が行われ、再レビューは
しません。デフォルトの予算 2 では、変更全体 → 修正 → 変更全体 と進んだレビューの最後の
ラウンドが Low より上のものを見つけると、そこで終わります。もっとループさせたいときは
`review.code.max_iterations` を上げてください。

diff がインラインに収まらなかった変更全体のラウンド（`coverage.round: partial`）も、
きれいに戻ってくればレビューを終えます。[coverage](#coverage) の助言はそのラウンドにも
当てはまります。

オプションが off のときの規則は上のとおりです。`review.code.max_iterations` の範囲で
critical と high（または `re_review_severities`）を見るもので、`review status` の
テキスト出力も変わりません。

**すべてのラウンドのレポートが残ります。** `consolidated.json` は現在のラウンドで、
次のラウンドがこれを置き換えます。これを書くたびに
`reviews/rounds/<sha12>-<round_id>.json` にもコピーが書かれ、スナップショットの sha と、
すべてのスナップショットに与えられる `round_id` で名付けられます -- code の
スナップショットは `reviews/review-target.json`、design のラウンドは
`reviews/design/review-target.json` にあります。sha だけでは足りません。同じツリーや
plan を凍結し直すと sha は繰り返し、2 つ目のラウンドが 1 つ目を上書きしてしまうから
です。同じラウンドへの後の書き込み -- `--only` の再実行、`review consolidate`、
`review triage` -- は、live のレポートと同じようにそのコピーを上書きします。現在の凍結の
後に前のラウンドの id のまま作られたレポート -- どのレビュアーもレビューを返さなかった
design ラウンドや、ラウンドのレビュアーが戻る前の `review consolidate` -- にはコピーを
作りません。同じツリーや plan を凍結し直した場合、その id は前のラウンドのキーだからです。成功した
レビュアーを `--only` で再実行すると、両方でそのレビュアーの前のレポートが置き換わる
ので、前の run だけが見つけたものはそのラウンドから消えます。失敗したレビュアーの
再実行では何も失われません。
[`--surrounding` の対](limits.md#measuring-what-surrounding-context-does) の 2 回の
run は 1 回の凍結を読む 1 つのラウンドです。2 回目の run のコピーが 1 回目のものを
置き換え、採点表ではその対は両方の run のコストと、2 回目の指摘とトリアージを数えます
-- 対はトリアージの前に取るので、トリアージが届くのは 2 回目の側です。
`optimization report` はこれらのコピーをレビュアー採点表のために読みます。0.11.0
より前のワークフローには live のレポートしか無く、それ以前のラウンドはすべて、
読めるレポートの無いラウンドとして報告されます。

<a id="the-second-round-only-diffs-the-fix"></a>

### 2 ラウンド目は修正だけを diff する

変更がブランチの場合も同様です。`--base main` は*最初の*ラウンドが何をカバーするかを
示すものです。後のラウンドを修正に絞り込むかどうかは別の問題であり、以前はこの 2 つ
が混同されていました。そのため、ブランチをレビューする通常の方法で、毎ラウンド
ブランチ全体が再送されていました。実際の 3 ラウンドのレビュー 1 件で計測したところ、
diff は 1,867 行から 3,228 行に増え、指摘は 11 件から 5 件に減り、指摘あたりの
コストは $0.20 から $1.00 になりました。

ラウンドの間にベースを変更すると、変更全体が再び対象になります。ベースが違えば
レビュー対象の定義が違うのであり、前の定義に対する修正に絞り込めば、今回誰も
尋ねていない問いに答えることになります。

すべてを `HEAD` に対して diff し直すと、1 行の修正を見るために、ラウンド 2 が
ラウンド 1 と同じコストを（レビュアーごとに）費やすことになりました。そこで
スナップショットは作業ツリーを git の tree オブジェクトとして記録し、次のラウンドは、
前のラウンドが実際にレビューしたツリーに対して diff を取ります。

```
$ dev-orchestra review snapshot
  strategy: git diff <previous round> <now>
  scope:    what changed since the last reviewed round, not the whole change
            whole change kept at .ai/reviews/review-target-full.diff
            reviewers also get the findings the fix was meant to address
```

60 関数の変更に続く 1 行の修正では、2 巡目の diff はレビュアー 1 人あたり 8,617 から
199 バイトになりました。

ツリーは使い捨てのインデックスを通して書き込まれます（`git stash
create` と同じ手法です）。そのため、ユーザー自身のインデックスには一切触れません。
また、新しいモジュールはたいてい変更の中で最も重要な部分なので、未追跡ファイルも
含まれます。使い捨てのインデックスは、ユーザーのインデックスを写して `HEAD` に戻したものから
始めるので、`git add` が読むのは stat の情報が変わったファイルだけです。空のインデックスから
始めるとすべてのファイルを読むことになり、WSL2 の `/mnt/c` にある大きなリポジトリでは 1 分を
超えていました。どちらから始めてもツリーは同じです。

**前提も一緒に渡されます。** レビュアーはステートレスで、他のレビュアーの出力を
見ないので、修正の diff だけでは目的の示されていない変更になります。何を正そうと
していたのかを知らずに「これは正しいか」には答えられません。そのため、インクリ
メンタルラウンドには次のものも含まれます。

- 修正が対処しようとした accepted の指摘（それぞれ 1 行）
- 凍結された変更全体である `review-target-full.diff` へのポインター
- 各指摘が実際に修正されたかを述べ、修正によって新たに生じた問題を報告し、
  列挙された項目が本物だと*仮定しない*よう求める指示

誰が何を報告したかは、意図的に省かれています。指摘は、まだ有効な別のレビュアーの
意見としてではなく、修正担当が作業の元にしたブリーフ（変更についての事実）として
届くので、レビュアー同士が互いの出力を見ることは引き続きありません。計測したところ、
前提のコストは約 80 トークンで、数千トークン分の diff の再送を置き換えます。

`review.context.surrounding: enclosing` のときは、修正ラウンドも、このラウンドの
ツリーから読んだ、修正の hunk を囲むシンボルを運びます —
[周辺コンテキスト](#surrounding-context) を参照してください。

スコープが絞り込まれるのは、インクリメンタルにする対象のラウンドがある場合だけです。

| 状況 | スコープ |
| --- | --- |
| 最初のラウンド | 変更全体 |
| 前のラウンドがレビューされ、accepted の指摘を生み、その後ツリーが変わった | 修正 |
| 前のラウンドで何も見つからなかった、またはすべて rejected だった | 変更全体 |
| 前のスナップショットが一度もレビューされなかった（レビュアーが失敗したので、スナップショットを取り直す） | 変更全体 |
| レビューされたラウンド以降、何も変わっていない | 変更全体 |
| `--base` を指定した | そのベースからの変更全体 |
| `--full`、または `review.incremental_rounds: false` | 変更全体 |
| 前のラウンドが修正だけで、Low より上のものが無く、`review.whole_change_recheck` が on | 変更全体（`recheck: true`。[変更全体で締めくくる](#closing-on-the-whole-change) を参照） |

2 行目より後の行はすべて、絞り込むと節約できる以上のコストがかかるケースです。
「一度もレビューされなかった」と「何も変わっていない」の行がなければ、通常の
スナップショットの取り直しが、いつの間にか空の diff になってしまいます。そして、
修正すべきものを何も生まなかったレビューに続くラウンドは、修正の確認ではなく
*新しい作業*のレビューです。レビュアーに渡すブリーフがないので、判断の拠り所の
ない断片ではなく、変更全体が渡されます。

**スナップショットを取り直す前にトリアージしてください。** スコープは accepted の
指摘が存在することを条件に絞り込まれるので、先にスナップショットを取り直すと、
再び変更全体が対象になります。絞り込まれたラウンドは、その accepted の指摘を
すべてのレビュアーに渡します。後のラウンドで修正ではなく変更全体を判断させたいとき
（`coverage.change` を解除したいとき、または修正が変更の多くを作り直したとき）は、
`--full` を付けてスナップショットを取ります。

**絞り込まれたラウンドが問題なしと言えるのは、修正についてだけです。** ラウンド 2
の `coverage.round: complete` は修正が完全にインライン化されたことを示すだけで、
ラウンド 1 でファイルとして渡された変更については何も語りません。そのため
`coverage.change` は別に引き継がれ、ラウンド 2 が `NO_FINDINGS` と答えてもそれは
解除されません。`review snapshot --full` は変更全体を再送します。それがインラインに
収まり、*その*スナップショットのレビュアーが 1 人でも `ok` で戻れば、
`coverage.change` は `complete` に戻ります。[Coverage](#coverage) を参照して
ください。

ツリーが記録されるのは、ラウンドがそれを使う可能性がある場合だけです。`--base` と
`review.incremental_rounds: false` はどちらも使わないことを示します。そして記録する
ということは、未追跡かつ無視されていないすべてのファイルをハッシュ化してオブジェクト
データベースに入れることを意味し、誰も ignore し忘れた大きなディレクトリがある
リポジトリでは、安くもなければ目立たなくもありません。そのようなスナップショットの
次のラウンドはツリーを見つけられず、変更全体を対象にします。これはフォールバック
先として安全な方向です。`review.context.surrounding: enclosing` は、囲むシンボルを
抽出するために、それでも diff の前にツリーを書き出します。これは `tree` ではなく
`surrounding.tree` として保持されるので、次のラウンドをインクリメンタルにする
ことはありません。

<a id="running-reviews-on-their-own"></a>

## レビューを単独で実行する

レビューパイプラインは、ワークフローの他の部分がなくても役に立ちます。

```bash
dev-orchestra review snapshot --base main
dev-orchestra review run
dev-orchestra review show
```

便利なフラグ: 一部だけを実行する `--only <id-or-role>`、デバッグ中に 1 つずつ実行
する `--sequential`、すべてのレビュアーに同じ追加の背景情報を与える
`--context "…"`、実行ごとの制限時間を上書きする `--timeout`。
