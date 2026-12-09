# DevFlowの設計

## 一つの配布と独立したワークフロー

DevFlow 0.20.0 は一つのプラグイン内に Plan と Implement を配置します。`dependencies` による兄弟プラグイン導入はありません。共通エントリーポイントと hooks が現在のセッションを対応するフローへ振り分けますが、Plan のエンジンが Implement を直接呼ぶ構成ではありません。

```mermaid
flowchart TD
    D[DevFlow Plugin] --> P[Plan]
    D --> B[Implement]
    P -->|全員の承認、人間の受け入れか設定による受け入れの後に保存（横に承認の記録）| F[Markdown計画ファイル]
    F -->|人間がパスを明示指定（/devflow:implement）| B
    F -->|/devflow:flow で始めた Plan：router のつなぎ開始| B
```

`/devflow:flow` で始めた Plan では、公開したプランから Implement へつなぐのは router です（下の「開始」）。この経路でも Plan のエンジンは Implement を呼びません。

Plan を使わずに作成した Markdown ファイルも Implement へ渡せます。Implement は Plan の run ID・状態ファイル・Python モジュールを理解する必要がありません。

1つのセッションで進める run は1つです。同一セッション内で2つのフローを重ねて使うことはサポートしません。手で始めるときは、一方を完了・キャンセルしてから、次のユーザー入力で他方を開始します。`/devflow:flow` のつなぎ開始は、Plan が終わった同じターンで Implement を始めます（Plan の終わりの後に人間の入力があったときは、手で始めます）。どちらの経路でも、進める run は1つです。セッションを分ければ、Plan は何本でも並行できます。Implement は作業場所を占有するワークフロー（`Workflow.occupies_workspace`）で、実装場所（プロジェクトか同じリポジトリの worktree）ごとに未完了の run を1つまで持てます。router はワークフローごとの分岐を持たず、各ワークフローが宣言した占有の有無と `Workflow.workspace(state)` だけで判定します。この制約が及ぶのは、同じ `.devflow` を持つプロジェクトルートの中だけです（worktree の中で始めた会話は worktree 側の `.devflow` を使います）。

## 制限せず、記録と確認をする

DevFlow は、ホストとレビュアーのツールを制限しません。

- **フック**は記録と状態の通知だけをします。`UserPromptSubmit`（入力と各ホストの明示操作）、`PreToolUse` と `PostToolUse`（各ホストの質問ツールだけ）の3つです。どのフックも、失敗してもツールや入力を止めません。
- **ランナー**は DevFlow 自身の操作の正しさを確かめます（1つのセッションで進める run は1つ、作業場所ごとに未完了の Implement は1つ、所有するセッションだけが run を変える、壊れた run と、外部の処理の途中で止まった run の扱い、開始は人間のコマンドから）。
- **スキルと指示文**が、守ってほしいことを頼みます（[信頼の考え方と注意](security.md)）。

内部タグ `AskUserQuestion` の質問は、実行前（`PreToolUse`）に問いの入力と「モデルが回答を事前に埋めたか」を毎回記録します。人間の判断に使えるのは、その記録があり、事前に埋められておらず、所有者の親の会話で、問い合わせより後に記録された回答だけです。Claude Code ではさらに、回答の記録が指す transcript を末尾から遡って読み、見つかった質問の `tool_use` の記録のうち一番古いものまでを巻き戻しの判定（`common/rewinds.py`）に渡します。Rewind で捨てた分岐にある回答、質問の記録が見つからない回答、transcript が読めない・途中で読めなくなった回答は使わず、`status` の `excluded_human_events` に理由付きで残します。遡る範囲は一番古い質問の記録までに限るため、それより前に元の記録がある写しが範囲内に現れると、写しを新しい分岐の先頭と見て今の回答を外したり、分岐の先頭の親の写しで捨てた範囲が狭まり、捨てた回答を通したりすることがあります（この切り捨てを維持すると決めた既知の制限です）。

## パッケージの構成

Python コードは `plugins/devflow/scripts/devflow_core/` の1つのパッケージです。コピーした共通コードや同期ツールはありません。

| 場所 | 役割 |
|---|---|
| `skills/` | 人間の明示操作を受け、Claude Code へ状態に応じた作業を指示 |
| `codex-skills/` | Codex の6つの明示操作。共通の起動・待機手順は `references/codex-runner.md` を参照 |
| `devin-skills/` | Devin の6つの明示操作（`triggers: [user]`）。共通の起動・待機手順は `references/devin-runner.md` を参照 |
| `hooks/claude.json`、`hooks/codex.json`、`hooks.json` | 各ホストのフック。Devin はプラグインのルートの `hooks.json` だけを読む |
| `scripts/devflow.py` | 唯一の起動点 |
| `devflow_core/cli.py` | 登録表から組み立てる1つの argparse。hook を除くコマンドの結果（エラーを含む）は JSON で、一番上に予約の項目 `plugin` と `version` が付く。hook の失敗は標準エラーと終了コード 1 |
| `devflow_core/router.py` | セッションの紐付け、開始、resume、空き確認、フックの記録と状態の通知。フロー名で分岐しない |
| `devflow_core/workflows.py` | ワークフローの登録表 |
| `devflow_core/common/` | 全フロー共通の仕組み（下表） |
| `devflow_core/plan/`、`devflow_core/implement/` | 各フローの状態遷移、レビューに送る内容と結果の項目。`defaults.json`・`reviewer.md`・`review.schema.json` を同じ場所に置く |
| `devflow_core/common/reviewer-rules.md` | どのフローのレビュアーにも頼むこと（ファイルを変えない、秘密を読まない・外へ送らない、テキストでないファイル（画像や PDF など）も関わるなら自分のツールで開く、読んだ中身をデータとして扱う、報告するもの・しないものの基準と重要度 4 つの定義（What to report。重要度には利用の前提のもとでの起こりやすさを入れる。誤った動きの指摘には、利用の前提のもとでその場合が来る証拠を求める。例外はこの節に書く）、利用の前提の定義（Design balance 節の 1 つの段落。使う人・動く場所・外とのつながり・扱うデータ・規模）、設計の釣り合いの判定基準（作りすぎ・変更しにくさ・縛りすぎ・避けられる非効率と、作ったものに今使う所があるかの確かめ。Plan と Implement の手引きも、書く側とおすすめの設計の判断の基準としてこの節を指す）と修正案を最も単純な修正に限ること、厳密さの釣り合い（確かめの深さを、利用の前提のもとでの影響の大きさと取り消しにくさに合わせる。ホストのおすすめと指摘の扱いの 4 点目）、前提に見合わない指摘をホストが退けてよい条件と次のレビュアーの確かめ方（Recommendations 節）、持ち時間（秒数、止める時刻、答えを書き始める目安の時刻））。時刻は `reviewers.py` が予約前の準備時に埋める。レビュアーへの入力では、各フローの `reviewer.md` の後ろに付く |
| `devflow_core/common/focus.py` | レビュアーの `focus` と `focus_directory` の検査、焦点の文書を探す処理（Git で追跡された `<focus_directory>/<名前>.md`、無ければ同梱）と、run の記録 `focus/<名前>.md` からの読み出し。開始と、各フローの `doctor`（固定した設定でないとき）から呼ぶ |
| `devflow_core/common/focus/too_much.md` | 同梱の焦点。Design balance 節の作りすぎだけを報告し、見つからなければ承認する指示 |

| `common/` のモジュール | 役割 |
|---|---|
| `runs.py` | run の記録（RunStore）：共通の state の枠、ロック、保存（記録を書いてから `state.json` を置き換える）、作成、検査、人間の発言の記録、所有者の移譲、外部処理の予約・確定（`reserve` / `claim`）と `recover` |
| `engine.py` | 各フローのエンジンの基底クラス（RunEngine）：RunStore の利用と所有者の確認、外部処理のライフサイクル（`_dispatch`：ロック内で予約 → ロック外で実行 → 予約が有効なら確定、古い結果は `late/`）、`recover`（人間の確認が必須）、共通の `status`（各フローの `summary` を含む）、凍結した設定の照合（`Workflow.frozen_config` を通す） |
| `process.py` | チェック、レビュアー CLI、git で共通の、時間切れとプロセスツリー停止付きの子プロセス実行。出力は大きさで止めず、メモリか、呼ぶ側が開いたログのファイルに書く。標準入力は、渡すものがなければ閉じる |
| `git.py` | DevFlow 自身の git の呼び出し。利用者の git の設定のまま、`GIT_DIR` などのリポジトリを差し替える環境変数だけを外す |
| `sessions.py` | セッション記録、人間の判断に使える回答の規則、事前に埋めた質問の判定、回答文の取り出し |
| `notices.py` | フックがホストに渡す状態の通知（run の状態、ランナーの場所、`bash_timeout_ms`） |
| `reviewers.py` | Codex / OpenCode / Claude / Devin の事前確認、`prepare_review` による入力準備、`run_review(PreparedReview, validate)` による予約後の実行、出力の検査。CLI ごとの違いは `CLI` のサブクラスに集める。トークン数の読み取りと、回の CLI の版もここ |
| `summary.py` | レビューの要約：各フローが自分の記録を直した共通の形（`source`）から、データを作る `build` と、決まった英語の短い Markdown を作る `render`。データはすべてを持ち（レビュアーごとの合計 `reviewer_totals` を含む）、Markdown は判断に要るもの（1 回 1 行の表、レビュアーごとの 1 行、失敗、残っている指摘、人間の決定）だけを出す。表のセルには決まった値だけを入れ、自由な文は表の下の一覧に置く。上限の確認で待っている間と run が終わったあとに、`status` と最終レポートに入る |
| `counts.py` | 前もって知らない名前（出来事の種類、ツールの名前）の、上限付きの数え方 |
| `settings.py` | 共有・ローカル設定と `hosts` の検査と重ね合わせ、レビュアー設定の共通規則 |
| `operations.py` | ホスト別の6操作の検出と、生の引数・本文の境界 |
| `startup.py` | 起動時の指定（`--reviewer`・`--max-reviews`）の解析と、最終設定への反映 |
| `arguments.py` | 終了やヘルプ表示を例外として扱う共通 argparse パーサー |
| `hosts/` | ホストの表（`Host`：表示名、実行ファイル名、質問ツール名、操作の接頭辞、プロジェクトの環境変数、面接の読み方など）、ホスト別の主会話判定、正規化、スキル探索場所、ネイティブ会話取得と診断。Plan の面接組み立ては含めない |
| `workflow.py` | 各フローが実装する契約（`Workflow` クラス）と、動作の表（`Command` / `Option`）。CLI の登録、所有者が要る操作（`needs_owner`）、振り分けはこの表から導く。共通層はフロー固有の state の項目を直接読まず、`summary` や `frozen_config` などの契約を通す |
| `environment.py` | 長い処理に要る Bash の待ち時間（`bash_timeout_ms`）、確かめた CLI の版と `doctor` の警告、MSYS2・Cygwin の Python の検出 |
| `errors.py`、`storage.py`、`review.py`、`paths.py` | エラーの系統、原子的な保存とロック、回数と承認の判定、インストール先とプロジェクトの根（`project_root`）。`storage.py` の `writable` と `writable_text` は、記録（UTF-8）に書けない文字（対にならないサロゲート）の確かめとエスケープ。使うのはレビュアーの CLI の出力が記録に入る所（答え、ツールと出来事の名前、CLI の出力から作るエラーの文を記録する Plan の `last_error` と `error.json`、Implement の回の `error` と `last_error`、`late/`、トークン数、CLI の版）。ほかから来る文字列（面接の transcript の本文、チェックの出力、公開のエラー、フックの入力、パス）は対象外 |

import の向きは一方向です。`common` はフローや router を import せず、フロー同士も互いを import しません。フローを import するのは登録表だけです。`tools/package.py` がこの向きと、各フローのリソースが揃っていることと、登録表がフローのパッケージと一致することを静的に検査します。ワークフロー名の正本は登録表だけで、設定ファイルの最上位のキーも、登録表を持つ CLI と router が検査します。

ワークフローを増やすときは、`Workflow` を実装したサブパッケージ（リソースを含む）を追加し、登録表に1行足します。CLI、router、status、配布の検査はそれに追従します。

## Plan の状態と正式保存

面接は設定 `plan.grill_skill` で指定した外部スキルを、Claude Code の `Skill` ツールから直接呼び出します。既定値は `grilling` です。この依存は Plan だけで使用し、実装フローの入力契約には含めません。Claude から呼び出せない設定のスキルなら止まり、外部スキルや権限を変更したり、別のスキルに黙って置き換えたりしません。

聞き取りのモードは設定 `plan.interview_auto`（`ask`・`recommended`、既定 `ask`）か起動オプション `--interview-auto` で選び、ほかの設定と同じく開始時に固定します（0.16.0 から）。固定設定にキーのない run は `ask` として読みます。`recommended` では、ホストが `plan/reviewer.md` の「Questions the host decided in the interview」節の 4 条件を満たす問いを自分で決めます。どの出どころでも決まらないが元に戻せて害が小さい細部は、プランの前提にします（同じ節が必ず聞くとするものを除く）。そのほかの問いと最後の完了の確認を人間に聞きます。見分ける基準はこの節の 1 か所にあり、ランナーは文の中身を判断しません。`plan seal` は、固定設定のモードで `decisions.json` のキーの組を検査します。`ask` では今までの 4 つ（`summary`・`decisions`・`constraints`・`open_questions`）だけ、`recommended` では自動の決定の `auto_decisions`（文字列の配列、空でもよい）を加えた 5 つを求めます。`auto_decisions` は今までの経路のまま、レビューのパケットの `decisions_and_constraints` に入ります。人間の答えが 1 つ以上要るという封印の条件は、どちらのモードでも同じです。

面接の記録は、Claude Code の会話の記録（transcript）とフックの記録から作ります。人間の発言は `UserPromptSubmit` の記録と照合し、`AskUserQuestion` の回答は `PostToolUse` の記録から取ります。会話の記録の知らない行・添付・ブロックの種類は読み飛ばして数え、`coverage.unknown_types` に種類ごとに出します。質問の回答が読めない形のときも、読み飛ばして数えます。会話の記録とフックの記録のどちらかで読めればその回答を使い、どちらでも読めなければ、その質問は回答なしとして残します。知っていて面接に入れない行（サブエージェントの記録、圧縮の境界と要約、自動の知らせなど）は、`coverage.ignored_records` に合わせて数えます。自動の知らせ（タスクの知らせ、サブエージェントの報告）は `UserPromptSubmit` にも届くので、同じプロンプトの ID の、なければ同じ文のものが1件だけのときのフックの発言と結び付け、人間の発言から除きます。どれか決められないときは、その文の発言を出どころ不明として残し、人間の回答に数えません。人間の発言を会話の記録の中に置けないとき、また会話の記録がないとき（Claude Code がパスを渡さない、ファイルが書かれていない）は、フックの記録だけで順番どおりの面接を作り、そのことを `coverage.mode` と `reason` に示します。このとき、フックの記録にない人間の文と質問は捨てず、最後に会話の記録の順で残します。会話の記録がないときは、自動の知らせと見分けられないので、元の依頼より後の発言を人間の回答に数えません（数えるのは質問の回答だけです）。止まるのは、記録が壊れているとわかるとき（JSONL の破損、同じ UUID で違う中身、質問のフックと会話の記録の食い違い）と、会話が Rewind で巻き戻されたとわかるときだけです。巻き戻しの判定（`common/rewinds.py`）は、会話の記録の `uuid`/`parentUuid` のつながりを追い、新しい分岐の先頭が、Claude の返事を含むそれまでの分岐を置き換えたときだけ巻き戻しとします。取り下げた発言（会話の記録に残ったままの分岐）では止まりません。添付や進捗、写しだけの記録は対話ではないので、それだけの範囲の置き換えは巻き戻しにしません。Claude の返事を含まない範囲の置き換えも同様です。親が null の新しい分岐（ファイルの最初の記録より前まで戻した場合）は巻き戻しと分からないので検知しません。読み取った範囲の最初の記録より前まで戻した分岐は、捨てた範囲が範囲の先頭から数えられるので、返事があれば検知します。会話の記録がないときは確かめられないので、フックの記録だけの面接のまま進みます。また、Claude Code の Rewind は次の発言が書かれるまで会話の記録に現れないことがあり、その間は検知できません。

`interview` → `planning` → `ready` → `reviewing` と進みます。通常の指摘は `awaiting_revision`、人間の判断は `awaiting_human`、技術的な停止は `paused_error` です。設定したレビュアー全員が同一ハッシュを承認したときだけ `completed` となります。レビュアーの実行が失敗した回は `ready` に戻り、次の `review` が設定の順で次のレビュアーを実行します（0.12.11 から）。`paused_error` に止まるのは、同じレビュアーの直前の回も失敗だったとき、レビューの最中にプランが変わったとき、レビュアーの子プロセスを完全には終わらせられなかった可能性があるときだけです（子プロセスの失敗はレビューの上限でも止まり、ほかの失敗は上限の質問を出すために `ready` に戻ります）。レビューの上限に達して承認が揃っていないと、次の `review` はレビュアーを起動せずに人間に確認します（`awaiting_human`、確認の種類は `review_budget`）。続ければ `ready` に戻り、やめれば `exhausted`、受け入れれば `accepted` です。`accepted` は、人間がその時点のプラン（最後のレビューのあとに直した、まだレビューしていない版でもよい）を受け入れたことで、`completed` とは別の終わり方です。答えの記録（`escalations/<id>-answer.json`）に、受け入れた版のハッシュが残ります。計画中のソースの変化は追いません。人数分を足すと合計 99 回を超えるときは、確認を出さずに `exhausted` で終わります。run の固定設定 `review_limit_auto`（`ask`・`continue`・`continue_accept`）が許すときは、確認を出した後、ホストが手引きの基準で決めたおすすめ（続ける・受け入れる）を `plan limit-auto` で渡し、ランナーが確かめてから進めます（0.13.0 から）。確かめるのは、開いている上限の確認の id、確認の後に人間の答えが記録されていないこと、所有セッション、設定がその選択を許すこと、続けるなら延ばした後の上限と `max_reviews` の差が `review_limit_auto_extra_reviews` 以内であること、受け入れるなら確定した成功レビューが1回以上あり、今のプランが記録と一致し、設定したレビュアーの直近の成功したレビューに critical・high がないこと（`common/review.py` の `serious_reviewers`）です。続けると上限をレビュアーの人数分上げて `ready` に戻り（レビューは始めません）、受け入れると `auto_accepted` で終わります。どちらも人間の回答ではなく、`resolved_escalations` にも入りません。決定・設定の値・回数・上限の前後・版・その版がレビュー済みか・ホストのおすすめの文を不変記録 `limit-auto/<質問の id>-continue.json` か `-accept.json` に残します。確かめに通らなければ state は変わらず、確認は開いたまま人間に聞きます。固定設定 `review_limit_auto_final` が `accept` の run で（`continue` との組み合わせは設定の誤りで、`ask` と組み合わせても効きません）、もう一巡足すと `review_limit_auto_extra_reviews` を超える上限では、おすすめが続けるなら、またはおすすめが受け入れるで critical・high が残っているなら、critical・high の条件を外して受け入れ、その記録を `schema_version` 2（ホストのおすすめ `recommended` と設定の値を足したもの）にします（0.14.0 から）。おすすめが受け入れるで critical・high が残っていなければ、ふつうの自動の受け入れで、記録は今までどおりです。

`completed`・`accepted`・`auto_accepted` では、スキルが `plan publish` と `plan report` を呼びます。ほかの終わり方（`exhausted`、`cancelled`）でも `plan report` を呼び、レビューの要約を見せます。出版状態 `publication.status` は `pending` / `publishing` / `published` / `error` / `disabled` を区別します。`completed` や `accepted` だけでは正式ファイルの保存成功を意味しません。

既定保存先は `docs/plans/` です。ファイル名は設定 `publish.filename` のテンプレートに `.md` を付けたもので、テンプレートで使える値は `{run_id}` と `{ticket}`（依頼中の最初の `REVIEW-10` のようなチケット識別子）です。既定の `"{ticket}"` では、チケット識別子があればその識別子、なければ `plan-<run-id>` で、0.7.2 までと同じ名前です。テンプレートに `{ticket}` があって依頼にチケット識別子がなければ、名前全体を `plan-<run-id>` にします。テンプレートは run の開始時に検査します。値をいちばん長い見本（チケット識別子 45 文字、run ID 29 文字）に置き換え、保存先のディレクトリの各部分と同じ安全な名前の規則と 128 文字の上限を当てます。実際の値は安全な文字だけでできていて、見本より長くならず、予約名にもならない（必ず `-` を含む）ので、公開のときには検査し直しません。固定した設定に `filename` がない run（0.7.3 より前に開始）は、既定の規則で公開します。公開するプランの横に、人が読める承認の記録 `<名前>.approval.md` を置きます。プランと承認の記録の両方の名前が空いている候補を、`<名前>`、`<名前>-<run-id>` の順に選び、どちらも使えなければ上書きせず止まります。正式ファイルはレビュー済み（`accepted` では人間が受け入れた）のバイト列と同じです。公開時に見出しやメタデータを付加して未レビューの変更を混ぜません。承認の情報は、横の承認の記録と `publication.json` にだけ書きます。

承認の記録の中身は、決まった英語の言葉で、プランのファイル名、承認の種類（`reviewers` か `human` か `config_recommendation` か `config_final`）、承認した者（レビュアーの id、人間と `AskUserQuestion` の答えの event ID、run の `review_limit_auto` 設定によるおすすめどおりの受け入れとその記録 `limit-auto/<質問の id>-accept.json`、または自動で続ける回数を使い切った後の `review_limit_auto_final` 設定による受け入れとホストのおすすめとその記録。`config_final` では、直近の成功したレビューに残った critical・high の行も付く）、承認した版のハッシュ、run ID、承認した時刻（run の `finished_at`）、公開した時刻、レビューの回数と上限、残っている指摘の数、最後の版がレビュー済みかです。中身は公開の予定と一緒に run の記録 `approval.md` として一度だけ作り、それを外へ写すので、途中で止まった公開を再開しても同じバイト列になります。受領 `publication.json`（`schema_version` 2）は、`approval`（`reviewers` か `human` か `config_recommendation` か `config_final`）、`approval_path`、公開の予定の時刻と同じ `published_at` を持ちます。`plan report` は、公開したプランと承認の記録の両方が今もそのバイト列か（`published_plan_matches_at_report`、`published_approval_matches_at_report`）を確かめます。

`exhausted` / `awaiting_human` / `paused_error` のプランを自動的に正式採用しません。

## Implement の状態遷移

```mermaid
flowchart TD
    I[implementing] --> C[ready_check]
    C --> K[checking]
    K -->|検証成功| R[ready_review]
    R --> V[reviewing]
    V -->|要修正| N[needs_revision]
    N -->|採否記録| I
    V -->|承認がまだ揃っていない| R
    V -->|同じコード版を全員が承認| D[completed]
    K -->|人の検証が必要| H[awaiting_human]
    V -->|人の判断が必要| H
    H -->|実際の返答を記録| I
    R -->|上限到達| H
    H -->|続ける| R
    H -->|設定でおすすめどおり自動で続ける（limit-auto）| R
    H -->|設定でおすすめどおり、または review_limit_auto_final で自動で受け入れ（limit-auto）| AA[auto_accepted]
    H -->|やめる| E[exhausted]
    H -->|受け入れて終える| A[accepted]
```

図は主要経路だけを示しています。人への問い合わせから戻る先は問い合わせ時の状態に依存します。例えば手動検証の承認後はレビュー待ちへ戻ります。レビュアーの実行の失敗は `ready_review` に戻って次のレビュアーへ進みます。技術的な失敗（同じレビュアーの連続した失敗、レビュー中の実装場所の変化、レビュアーの子プロセスが残った可能性）は `paused_error`、人間の中止は `cancelled` です。上限の確認から自動で進む 2 本の経路は、run の固定設定 `review_limit_auto` が許し、ランナーが条件を確かめたときだけ通り、人間の回答としては記録しません。終わった run（`completed`・`exhausted`・`cancelled`・`accepted`・`auto_accepted`）は、取り消しても変わりません。

計画の実装・修正は現在の Claude Code のメインセッションが担当し、サブエージェントに分けることもできます。Python ランナーが新しい Claude セッションを起動することはありません。ランナーは明示的なアクション単位で進み、Claude は返された状態を読んで次のアクションを選びます。

実装場所（workspace）は、開始時に Claude が選んだプロジェクトそのものか、同じリポジトリの別の worktree です（`start --workspace`）。開始時にパス、リポジトリ、ディレクトリの同一性を固定し、その後のチェックポイント・チェック・レビュー・最終レポートのたびに確かめ直します。`start` は、実装場所を決めて入力計画を読んだあと、ベースラインを取る前に、各レビュアーの事前確認をその実装場所で行います。準備できていないレビュアーがあれば run を作りません。確認を待つ間に実装場所が置き換わっていないことを確かめ直してから、ベースラインを取ります。

## 同じコード版の定義

スナップショット ID は、対象範囲の相対パス、ファイル内容のハッシュ、サイズ、実行属性から計算します。時間や Git のステータス表示そのものでは決まりません。

Git モードでは、対象範囲内の追跡済みファイルと Git に無視されていない未追跡ファイルを読みます。`files` モードは Git を使わず、明示した範囲を列挙します。自動的に片方から他方へ切り替えません。

開始時の作業ツリーをベースラインにし、そこから現在の候補までの累積差分を各レビューへ渡します。HEAD だけを基準にすると、開始前の利用者の変更を Implement の変更と誤認するためです。

スナップショットは、ファイルごとのパス・sha256・サイズ・実行属性・バイナリかどうかの一覧で、ファイルの中身は持ちません。ハッシュは読みながら計算するので、ファイルの大きさや数で止まりません（JSON の記録が読み込みの上限 64 MiB を超える、対象がおよそ 25 万ファイル（パスの長さによる）を超える範囲だけは、開始時に範囲を絞るよう求めます）。開始時の中身は、差分を作るために次のように取り出せるようにします。

- Git の index にあるものと同じバイト列の本文ファイル：Git 自身が計算した ID（`git hash-object --no-filters`）を記録し、後で `git cat-file`（置換参照を使わない）で取り出します。
- それ以外の本文ファイル（開始前の変更、未追跡のファイル、`files` モードの本文ファイル）：開始時に1回だけ run の `baseline/<sha256>` にコピーします。
- バイナリファイル：差分に中身を出さないので、何も残しません。

checkpoint では、開始時からの変更の一覧（`snapshots/NNN.json`）と差分のファイル（`snapshots/NNN.diff`）を1回だけ書きます。候補の全ファイルの一覧は、開始時の一覧に変更を当てると得られます。

バイナリの変更（変更の一覧のうち `binary_changes` に入るもの）は、パスと前後の sha256 の組をキーにします（ファイルがない側は `null`）。人間が確かめた記録は state の `binary_attestation` に `{"inspected": [{"path", "before_sha256", "after_sha256", "resolution"}]}` の形で持ち、`binary_changes` の質問への「続ける」の答えだけから作ります。checkpoint では、新しい候補のバイナリの変更とキーが合う記録だけを残します（記録の大きさが今の変更の数を超えないためです。中身を A→B→A と戻すと A をもう一度聞きます）。0.14.0 の形 `{"snapshot_id", "resolution"}` は、`snapshot_id` が候補と同じならその候補のバイナリの変更すべてを確かめた記録として読み、次の checkpoint で新しい形に置き換えます。確かめた記録のないバイナリの変更（`uninspected_binary_changes`）は、固定設定の `binary_changes` が `"ask"` なら質問に出し、`"warn"`（既定）なら聞かずに、それがあってバイナリの変更のキーの集まりが直前の checkpoint の記録と違うときだけ、checkpoint の結果に警告として付けます（state には保存しません）。固定設定にキーのない run は `"ask"` として読みます。同じ一覧を、設定に関係なく、パケットと要約にも入れます。

スナップショット保存中にファイル一覧・属性が変わった場合は止まります。これは同時編集を見つけるための検査であり、ファイルシステム全体をロックする仕組みではありません。チェックやレビューの後にもハッシュを確かめ、古いコードに対する結果を新しいコードへ適用しないようにします。

## 検証・レビュー・回数

1. 実装の説明と候補のコードを固定します（チェックポイント）。
2. 必須のチェックを実行します。未設定なら人の実確認を求めます。
3. レビュアー CLI を事前に確認します（`--version` と、使うサブコマンドの `--help` に、DevFlow が渡すフラグがあること）。ここで失敗しても回数は消費しません。
4. 外部送信前にレビュー枠を予約し（`inflight`）、パケットを保存します（Implement の差分は、checkpoint で保存した `snapshots/NNN.diff` を指します）。
5. ロックを外して、指定のレビュアーを1回だけ起動します。レビュアーは Implement では実装場所で、Plan ではプロジェクトで、利用者の CLI の設定のまま動き、自分のツールでファイルを読みます。返ってきた答えの点検（厳密な JSON として読むことと、ワークフローの点検。Implement では返された版がレビュー中の版と同じことも含む）はここで行い、断られたときは、出し直しに対応した CLI では同じ会話の続きをもう1回だけ起動します（新しいレビューではなく、元の制限時間の残りだけを使います）。チェックの実行も同じ手順です。その間も人間の発言は記録できます。
6. ロックを取り直し、予約が今も有効か、対象が変わっていないかを確かめます。cancel や recover の後に返った結果は `late/` に残すだけで、run は変えません。
7. 各指摘の採否を記録し、必要なら Claude Code が修正します。

最初のレビューの上限は `max_reviews`（既定 6、1〜99 で設定）で、設定したレビュアーの順に1人ずつ回します。送信後の失敗も数えます。上限に達して承認が揃っていないと、次の `review` はレビュアーを起動せずに人間に確認します（続ける・やめる・受け入れて終える）。run の固定設定 `review_limit_auto` が許すときは、ホストのおすすめ（続ける・受け入れる）を `limit-auto` で渡し、ランナーが条件（Plan の節に書いたもの。Implement の受け入れでは、実装場所が最新の checkpoint のままでチェックが通っているか人間が検証を認めたことも）を確かめてから、人間に聞かずに進めます。記録は `limit-auto/` に残し、人間の回答（resolutions）には入れません。続ければ、レビュアーの人数分だけ上限（state の `review_limit`）を上げ、同じ順序で数え続けます。この確認と回答では、同じスナップショットへの承認を消しません。合計は 99 回までです（記録の番号が 2 桁のため）。レビュアーの失敗は、同じスナップショットに対する他のレビュアーの承認を取り消しません。返答が得られなかったからといって枠を戻さず、再開時にもリセットしません。レビュアーの実行が失敗した回は、記録に失敗として残して `ready` / `ready_review` に戻り、次の `review` が設定の順で次のレビュアーを実行します（同じ回のやり直しではなく新しい回です。レビュアーが 1 人だけなら、次の回は同じレビュアーです）。止まるのは、同じレビュアーの直前の回も失敗だったとき（回復して失敗と記録した回を含む。この場合の `last_error` には、続けて失敗したレビュアーと 2 つの回の番号、原因を直してから resume コマンド（Codex では `$devflow:resume`、ほかのホストでは `/devflow:resume`）を使うことが入ります）、レビューの最中にレビューの対象が変わったとき、レビュアーの子プロセスを完全には終わらせられなかった可能性があるときです。子プロセスの失敗だけは上限の回でも止まり、ほかの失敗は上限の回では `ready` に戻り、次の `review` が人間の確認を出します。

上限の確認が開いていて、run の固定設定 `review_limit_auto` が `ask` 以外のとき、`status` を返すすべての返事（`review`・`status`・`limit-auto`・`resolve` など）は、先頭に `next_step` を置きます（0.16.1 から）。`next_step` は英語の一文で、2 つの設定の値と、それが `status` の `config` の中の項目であることを書きます（0.13.0 で固定した run には `review_limit_auto_final` がなく、`ask` と読むことも書きます）。そして、手引きの review limit の手順 0〜4 に従うこと、`limit-auto` を呼ぶのは設定が当てるおすすめがあり、それと実際に当たる決定が人の決定と食い違わないときだけで、ほかは手順 4 で人に聞き、断られたときや結果が不明なときは手順 3 に従うことを書きます。文は `common/review.py` の `limit_auto_next_step` が作り、`RunEngine.status()` が結果の辞書の先頭に置きます。トップレベルの `--run RUN_ID status` も `flow` より前に置きます。大きな出力の先頭だけを見せるホストでも、目に入るようにするためです。問いの後に人の答えが記録されたとき（手順 0）、人の答えの記録（`events_error`）や自動の決定の記録（`limit_auto_decisions_error`）を読めないときは出しません。出ないことは、設定が `ask` であることを意味しません。要約を作れないとき（`review_summary_error`）は出します。`next_step` は返事にだけ足し、記録には入れません。Plan の `plan report` は `report.json` に保存する前に外します。flow の chained start（`implement start --from-plan`）が成功したときも、上限の設定にかかわらず、返事の先頭に `next_step` を置きます。中身は、この Implement run を同じ手番で続けること、Implement の手引きが挙げる止まる所までは手番を終えないこと、です。呼び直して、すでに上限の確認で待つ run が返ったときは、chained の文の後に上限の文をつなぎます。

設定したレビュアー全員の合格が **同じスナップショット ID** に揃ったときだけ早期完了します。上限の確認では、実装場所のコードが候補と一致することを確かめてから、今の版を承認しているレビュアーを示します。最後に許されたレビューの後に修正し、上限で「やめる」を選んだ場合は、最終修正がレビューされていないことを報告します。上限で「受け入れて終える」を選ぶと `accepted` で終わります。答えを記録する前に、実装場所のコードが最新の checkpoint のままで、そのチェックが通っている（または人間が検証を認めた）ことを確かめます。受け入れた版は resolutions の記録の `snapshot_id` です。設定によるおすすめどおりの受け入れ（`auto_accepted`）も同じ条件を確かめ、受け入れた版は `limit-auto/<質問の id>-accept.json` の `version` で、最終レポートに `auto_acceptance` として入ります。チェックの再試行上限はレビュー上限と別管理です。

## レビューのパケットとレビュアーの CLI

パケット（形式 2）はレビューのデータだけで、レビュアーへの指示文（各フローの `reviewer.md` と、その後ろの共通の `common/reviewer-rules.md`）は `reviewers.py` が1回だけ前に付けます。共通の文の持ち時間と時刻は、その回の起動の直前に埋めます。焦点を付けたレビュアーには、`common/reviewer-rules.md` の後ろに焦点の文書を `focus` の順に足します。焦点の文書は run の開始時に記録 `focus/<名前>.md` へ写して固定し、レビューのたびにその記録から読みます。

- **Implement**：プランの本文とパス、実装の説明、実装場所（パス、ブランチ、開始時のコミット）、変更の一覧（パス、変更の種類、前後のモード・サイズ・ハッシュ。中身は入れない）、差分のファイルのパス（checkpoint の `snapshots/NNN.diff`）、`context_paths`（先に読んでほしいファイル）、チェックの結果（出力は入れず、ログのパス）、過去のレビューの全文、採否、人間の判断、人間が確かめた記録のないバイナリの変更のパス（`uninspected_binary_changes`。`binary_attestation` は入れません。確かめた変更は `changes` の `binary: true` のうちこの一覧にないもので分かり、人間の答えは人間の判断に入っています）。
- **Plan**：プロジェクトのパス、最初の依頼、面接の原文、決定、プラン、過去のレビューの全文、採否、人間の判断。

差分のファイルは、開始時から今までのスナップショットの範囲の変更を、Git の unified diff と同じ形で書きます。空のファイルの追加・削除、モードだけの変更、バイナリの変更にも、必ず見出し（`diff --git`、`new file mode`、`old mode` / `new mode`、`Binary files … differ`）を付けます。

レビュアーの CLI ごとの違いは、`reviewers.py` の `CLI` のサブクラス（`Codex`、`OpenCode`、`Claude`、`Devin`）に集めます。サブクラスは、使うサブコマンド、引数、標準入力、答えと動きの読み方を持ちます。事前確認（`preflight(config, cwd=...)`）は、引数に含まれるオプション（`--` で始まるもの）が、CLIまたはサブコマンドの `--help` にあることを確かめます。Claude は `claude --help` です。そのあと、サブクラスの任意の `check_cwd` が、レビューでその CLI を起動するディレクトリ（`cwd`）で動けるかを確かめます（書かなければ何もしません）。今あるのは `Devin.check_cwd` だけで、存在しないモデル名で `devin --print` を起動し、信頼していないディレクトリの断りの文（`Refusing to run in an untrusted workspace`）が stderr に出て終了コードが 0 以外のときだけ失敗にします。判定できないときは通しますが、レビューで断られたときは `failure_hint` が信頼の手順を示します。実行ファイルは、ランナーのカレントディレクトリから見た絶対パスにしてから、version・help・`check_cwd`・本番のレビューのすべてで同じものを使います。`doctor` の各レビュアーの結果は `reviewers.readiness` で作ります。DevFlow が加えるのは、モデルと effort、承認を待たないこと（Codex には `approval_policy="never"` を渡す。OpenCode の `opencode run` は、利用者の設定で確認が要る操作を、自分で断って続ける）、JSON での出力、結果のスキーマ（Codex）、作業ディレクトリと `PWD`、標準入力（Codex にはプロンプトを渡してから閉じ、OpenCode と Devin は初めから閉じる）だけです。Devin には入力を `--prompt-file` のファイルで渡し、`--export` の ATIF の記録から答え（最後のエージェントの発言）と動きとトークン数を読みます。Devin の標準出力はエージェントの発言を区切りなしでつなぐので、答えには使いません。記録が無い・読めないときは、答えが無いとして失敗にします。答えの点検（厳密な JSON として読むことと、ワークフローの点検）で断られたとき、サブクラスの任意の `follow_up_arguments` が同じ会話を続ける引数を返し（書かなければ None で、出し直しはしません）、`run_review` がその回の中でもう1回だけ起動します。Devin は1回目の export の `session_id` を `--resume` に渡して会話を続け、同じモデルと effort、断られた理由とスキーマを埋めた依頼文（`common/answer-follow-up.md` の雛形）で、記録は `follow-up/` に置きます。出し直しがあったときは、その回の活動とトークン数は最後の回の記録から読みます（Devin の export は会話全体の累計）。活動には `answer_follow_ups`（0 か 1）が出ます。新しい CLI は、サブクラスを1つ書いて `CLIS` と `settings.REVIEWER_KINDS` に名前を足せば加えられます。トークン数は、サブクラスの `tokens` が CLI の名前のまま、平らな「名前 → 数」で返します（書かなければ unknown）。Codex は `turn.completed` の `usage` がスレッドの累計なので、スレッドごとの最後の値を足します。OpenCode は `step_finish` の `tokens` が1段階分なので、全部を足し、入れ子は `cache.read` のようにつなぎます。トークン数は答えの成否と関係なく、回の出力（`review-processes/NN/stdout.jsonl`。出し直しがあれば `review-processes/NN/follow-up/stdout.jsonl` を優先）から読み、成功・失敗・回復のどの回の記録にも残します。確かめた版を `environment.CHECKED_VERSIONS` に足すと、それより新しい版で `doctor` が警告します（足さなければ警告しません）。文章で返る答え（Codex の `final-response.json`、OpenCode の最後のステップの文章）は `answer_value` で読みます。答え全体がちょうど1つの ` ```json `（または言語名なし）のコードブロックなら、その中身を厳密な JSON として読み、中身には手を加えません。囲みの外に文章がある答えなど、ほかの形は今までどおり失敗にします。OpenCode には答えの形を強制する選択肢がないためです。プロンプトでは、出力スキーマをコードブロックで囲まずに載せます。入力の最後（パケットの後）には、答えの形の念押し（`reviewers.ANSWER_REMINDER`）を全レビュアー共通で1回置きます。答えの形の指示が長いパケットの前にしかないと、分析の文章を JSON の前に書くモデルがあったためです（Devin の swe-2-high で実測）。

出力の検査は、壊れているとわかるときだけ失敗にします。

- Codex：最初の thread を主とし、主な thread の turn が失敗した、または完了しなかったとき。答えは Codex が書く最後のメッセージのファイルから読みます。
- OpenCode：最初のセッションを主とし、主なセッションのエラー、最後に始まった段階が `stop` で終わらなかったとき（終わりの出来事がない場合を含む）、答えがないとき。
- 両方：答えの JSON が厳密でない（重複キーなど）か、記録に書けない文字（対にならないサロゲート）を含むか、スキーマに合わないとき。答えは書き換えず、そのまま受け付けるか断るかのどちらかです。

ツールの呼び出し、サブエージェント（ほかの thread・セッション）、CLI が立ち直ったエラー、知らない種類の出来事は、止めずに種類ごとに数えます（`activity`）。名前が記録に書けないときは、名前がないときと同じく `(unnamed)` として数えます。CLI の出力から作ったエラーの文は、記録する所（Plan の `last_error` と `error.json`、Implement の回の `error` と `last_error`、`late/`）で `writable_text` を通します。回ごとの数は、両フローとも `status` と最終レポートの `reviews` に出ます。`reviews` の各回は、番号、レビュアー、状態（`dispatched`・`succeeded`・`failed`）、受け付けた回の判定（`verdict`）と動きの数、対象（Implement は `snapshot_id`、Plan は `plan_hash`）を持ちます。

## 長い処理と Claude Code の Bash

`review` と `check` は、1回のランナーの呼び出しの中で外部の処理を待ちます。ランナーの結果と状態の通知は、次の `review` と `check` に要る Bash の待ち時間（`bash_timeout_ms`：外部の処理の制限時間、事前の処理の時間、余裕）を、その時点の状態から返します。Claude はこの値を小さくせずに渡し、Claude Code の普通の実行の上限より大きいときはバックグラウンドで実行して、終わりの知らせを待ちます。普通の実行が上限に達した場合も、Claude Code はそれをバックグラウンドへ移すので、DevFlow は `BASH_MAX_TIMEOUT_MS` に依存しません。

## 状態保存と復旧

対象プロジェクトの `.devflow/runs/plan/RUN_ID/` と `.devflow/runs/implement/RUN_ID/` に、計画、設定、ベースライン、スナップショット、チェック、レビュー、採否、人間の発言を保存します。確定記録は上書きしません。レビュアーへの入力、ログ、生の出力は、両フローとも `review-processes/NN/` に置きます。受け付けたレビューの `reviews/NN/review.json` は、フローで形が違います。Implement はレビューの答えそのもの（レビュアーと動きの数は state の `attempts` に記録）、Plan は答え（`result`）を、レビュアー（`provider`）、プランのハッシュとレビューした版の番号（`plan_version`）、動きの数（`activity`）、トークン数（`tokens`）、時刻（`started_at`・`finished_at`）と一緒に包んだもの（`schema_version` 2）です。Plan の失敗した回の `error.json` と回復した回の `recovery.json` にも、時刻、トークン数、版の番号が入ります。直しの記録 `reflection.json` は、前後の版の番号と、足した行と消した行の数（直したときに1回だけ数える）を持ちます。

- **run の state**（`schema_version` 11）は、全フロー共通の枠（`owner_host`、`owner_session`、`event_ids`、`inflight`、`escalation`、run が初めて終わった時刻 `finished_at` など）と、各フローが宣言した項目だけを持ちます。処理中の状態（チェック中・レビュー中）と `inflight` は必ず一致します。それより古い形式（0.1.x の 1、0.2.x の 2、0.3.x の 3、0.4.0 の開発中の 4 と 5、0.4.x の 6、0.5.x の 7、0.6.x の 8、0.7.x の 9、0.8.x〜0.12.x の 10）の run は `unsupported`、読めない run は `invalid` として扱います。`unsupported` の run は開始を止めません。読めない Implement の run は、実装場所が分からないので Implement の開始と再開だけを止めます。読めない Plan の run、読めないセッション記録、run ID の形でない名前は開始を止めず、doctor の警告に出ます（警告と判定は、同じ `RunStore.scan` の記録と同じ関数 `blocks_workspace_check` を使います）。
- **所有者**は run の `(owner_host, owner_session)` で決まります。セッション記録（`.devflow/sessions/<ハッシュ>.json`）は、そのセッションが見ている run か、開始待ちのどちらか一方だけを持ちます。終わった run と `unsupported` の run への紐付けは、次の通常入力（バックグラウンドの処理の終わりの知らせを含む）で外します。status / doctor では外しません。そのため Claude は、run ができたあとの操作に `--run RUN_ID` を付けます。
- **run を変える操作**は、`--session` に所有者のセッションを渡したときだけ受け付けます（`Command.needs_owner`）。Claude Code ではさらに、`CLAUDE_CODE_SESSION_ID` が呼び出し元の会話を名指せるとき、その値とも一致する必要があります（`common/sessions.py` の `require_caller`）。会話が Rewind やフォーク（Orca の rewind、`--fork-session` など）で別のセッションに代わったあと、古い `--session` のままの操作は止まります。環境変数がないとき（人間が外の端末から動かすとき）は今までどおりです。`status`、`doctor`、人間専用の `recover` は所有者を問いません。
- **開始**は「開始待ちの記録 → run の作成 → 紐付け」の3段階です。run は一時ディレクトリに全部作ってから rename で置くので、途中の状態の run は現れません。途中で止まった場合、次の入力で、作成済みなら紐付けを完了し、未作成なら開始待ちを取り消します。runner の `start`（Implement）は、開始待ちと引数を dispatch ロックの中で確かめた後、ロックを外してスナップショットと開始の記録を一時ディレクトリ（`.creating-<run_id>.start`）に準備し、ロックを取り直して、開始待ちが同じことと作業場所が空いていることを確かめてから run を作ります。status / doctor はロックを取らないので、準備中の一時ディレクトリも作りかけとして表示します。
- **つなぎ開始**（`implement start --from-plan PLAN_RUN_ID`、0.14.0 から）は、`/devflow:flow` で始めた Plan の後にホストが呼びます。router は、Plan の run をその会話が所有すること、flow の印（Plan の `request.json` の `raw_prompt` が flow コマンド）、終わり方（`completed`・`accepted`・`auto_accepted`）、公開済みで公開の記録のハッシュが承認したプランと一致すること、終わった後に再開されていないことを確かめてから、手で始める開始と同じ開始待ち・準備・確定の前の照合・作成の流れで Implement の run を作ります。開始待ちの最初のイベントは Plan の run の最後の prompt イベントの写しで、起動オプションは読まず、`request.json` の `intent` は `start_from_plan`（Plan の run の ID、プランのハッシュ、公開したプランと承認の記録のパス）です。確定の前に、Plan の run のロックの中で確認をやり直します。同じ Plan から呼び直すと、その Plan からつないだ run（この会話の終わっていない run）を `already_started` 付きで返し、新しい run は作りません。手で始める `start` は、開始待ちのイベントが `/devflow:implement` の入力であることも確かめます。
- **resume** はフックの中で行います。紐付けを先に書き、その後で所有者の変更・resume の依頼の記録・回答の境界の更新を1回で確定します。
- **人間の発言**（`events/<ID>.json`）はフックの入力そのものを保存します。
- 状態の更新は、新しい記録を本来の場所に書いてから、最後に `state.json` を一時ファイルから置き換えて確定します。`state.json` が指す記録は、どの瞬間もディスクにあります。置き換えの前に止まった保存はなかったことになり、その操作をもう一度実行します（チェックやレビュアーの後の保存なら、処理の途中で止まったときと同じく `recover` で終えます）。確定した記録は書き換えず、どの記録の一覧にもない前の残りのファイルだけを置き換えます。`status` などの表示は何も変えません。

ロックの順序は dispatch → run → publish の一方向だけで、外部処理の間はどのロックも持ちません。publish ロック（`.devflow/publish.lock`）は、Plan の公開で、公開先の名前を選んでから計画と承認記録を書き終えるまでを直列にします。名前を選ぶときは、存在するファイルに加えて、ほかの Plan の run が保存した公開の意図（`publication.path` と `approval_path`）も使用中とみなします。意図は書き出す前に保存するので、書き出しに失敗した run の名前は、やり直しのために予約されたままになります。ロックが残っても、時間だけを見て自動削除しません。中断されたレビューやチェックは実行されたかもしれないため、人間がプロセスの終了を確かめてから `recover` で復旧します。自動復旧で外部モデルへ再送信することはありません。

終了時には実際の作業ツリーを確かめ直し、`reports/final-XXXXXX.json` へその時点のレポートを確定保存します。`status` は保存したレポートを返します。後日ソースが変わった場合に過去のレポートまで書き換える設計ではなく、現在のライブ状態の証明と混同しないでください。

報告では `workspace_matches_checkpoint_at_report`、`final_workspace_verified`、`final_snapshot_reviewed` を分けます。最終スナップショットを取得できなかった場合、`unreviewed_final_changes` を `null` にして不明と表し、変更なし・確認済みとは扱いません。

## 拡張時の原則

- プロジェクト固有のテスト・ビルドは `checks` 設定で交換し、フロー本体へ Unity/Next.js 等の条件分岐を埋め込まない。
- レビューの入出力、状態遷移、プランファイルという境界を保つ。
- 共通の仕組みは `common/` に1つだけ置き、Plan 特有のインタビューと Implement 特有のソース編集を混ぜない。
- エージェントの内部（ツールの名前、記録の行の種類、出来事の種類）の許可の一覧を持たない。知らないものは読み飛ばして数え、失敗にするのは壊れているとわかるときだけにする。
- 新機能は必ず中断・失敗の経路までテストする。
- 自動化を増やす場合も、Claude Code と各 CLI の利用者の設定や、人間の承認を無効化しない。

## 0.8.0 のホスト連携

単一の plugins/devflow に `.claude-plugin/plugin.json` と `.codex-plugin/plugin.json` を置き、
版を一致させます。Claude は skills/ と hooks/claude.json、Codex は codex-skills/ と
hooks/codex.json を使います。双方とも5操作を明示的に起動し、Codex の
agents/openai.yaml は policy.allow_implicit_invocation: false です。
両 marketplace は同じ plugins/devflow を指します。

common/hosts/ はネイティブ入力・会話レコード・ホスト診断を担当します。
ランナーの全操作とホストを受け取る内部 API は、host の明示を必須にし、既定ホストを設けません。
引数解析だけで終了する --help / --version はホスト指定を必要としません。
両ホストの起動コマンドは uv --no-cache run --offline --no-project --no-config --no-python-downloads で共通です。
Plan の会話組み立ては plan/ に残し、Claude の capture_interview の分割は行いません。
Codex は短時間だけ既存 CLI の app-server stdio API を使って、実 ID を照合し、
thread/items/list の全ページから可視の発言を取得します。推論・コマンド出力・子の発言は取り込みません。
取得結果 `Conversation` は可視レコードと、読み飛ばした種類の件数を返します。
未知の項目・非テキストブロックは `coverage.unknown_types`、既知の推論・コマンド出力・async配信は
`coverage.ignored_types` に数えます。APIの件数は取得したセッション全体が対象です。
面接の前段で所属不明の質問を除く場合も unknown_types に数え、子の質問は ignored_types に数えます。
独自の常駐サービスや Codex JSONL パーサーは追加しません。

共通イベントは event_id / recorded_at / kind / payload の枠を保ちます。
payload は host・session_id・agent_scope・origin・operation・outcome・実 tool ID・質問入力・回答を持ち、
source にネイティブの元 JSON を保存します。内部の AskUserQuestion は意味を表す共通タグです。
ホストの会話記録に架空の Claude イベントを書きません。
未確定の回答は outcome=unknown のままにし、元データにない is_error を補いません。
status の事前入力件数・承認候補・面接取得は、正規化された agent_scope=main を必要とします。
Codex の JSON 文字列の回答を厳密に読み、question ID ごとの文字列配列を保ちます。
承認候補は同じホスト・実セッション・親の質問・実行前記録・非事前入力・実回答を必要とします。
Pre / Post の質問ID・質問文・選択肢も一致する必要があります。共通の question_matches を
承認候補と Codex 面接取得で使い、Codex は turn も照合します。両ホストとも画面が後から埋める
answers / annotations は比較から除きます。不整合な結果は承認に使わず、面接取得はエラーにします。
届いた未回答・失敗・取消・中断・未確認の Post は原文で残し、source の hook_event_index と
outcome で元イベントへ対応させます。存在しない Post は作りません。
親子は session ID だけでは分けず、agent_id と実 turn ID も確認します。
主会話の判定規則はホスト連携に置きます。対応版 Claude のフックでは agent_id が子を表すため、
agent_id が空なら main、空でなければ subagent とします。
Codex は空でない agent_id を subagent とし、agent_id がなくルートの入力 turn と照合できれば main、
照合できなければ unknown です。Codex の通常入力の origin も unknown とし、人間の回答数へ加えません。
質問の件数は質問ツール1呼び出しを単位とし、質問IDごとの回答配列は本文で保持します。
会話APIの項目順とフックの記録順を優先して併合し、captured_at は新規イベントでミリ秒まで保存します。
秒精度の既存イベントや同じミリ秒などで混在順が確定しない場合は source.ordering_ambiguous を示します。
anchorは次のnative項目の直前にある挿入位置です。同じ位置のフックは記録順を保ち、
native時刻が単調な場合は、同時刻のnative項目をその左に置きます。
同じturnのnative時刻が逆転した場合は、そのturnの全フックにordering_ambiguousを付けます。
この場合も元の記録順を維持します。別turnの時計の逆転だけではフラグを付けません。

Codex の会話APIは1呼び出し30秒、取得は1ページ100項目・最大10,000ページです。
明示的な --session を持つ plan doctor は初期化・ルート識別・先頭1ページの疎通を調べ、
面接前の診断に使います。run指定時は(owner_host, owner_session)と呼出元が一致する場合だけ接続します。
一致しない場合とセッション指定なしでは、固定設定の診断と checked=false / ready=null / 理由を返します。
セッションなしの診断と全体doctorは制限値の表示だけで、APIへ接続しません。
成功は全ページ取得や将来の seal を保証しません。終了時の wait / close の失敗は元の取得エラーを上書きしません。

run 形式11（0.13.0 から。形式10は 0.8.x〜0.12.x）では owner_host、escalation.host、イベントの host を照合します。
別ホストの resume と変更操作は理由を示して止めます。
セッション形式3のファイル名は sha256(session_id) のまま、上書き・削除の前にホスト衝突を確認します。

| SessionInfo | 新しい開始 | status / doctor | 次の通常入力 |
| --- | --- | --- | --- |
| current / run | run の状態に従う | 表示のみ | 完了・unsupported の run なら解除 |
| current / pending_start | 妨げない | 自分の開始待ちだけを表示 | 適用済みなら紐付け、未適用なら破棄 |
| unsupported / run または pending_start | 妨げない | 形式と推定 host=claude を表示 | 同じホストで空の形式3記録へ置き換えて解除 |
| invalid | ほかのセッションの開始は妨げない（そのセッション自身は読めないので開始できない） | 理由を表示（doctor の警告） | フックは exit 1、stdout 空、stderr に理由 |

unsupported は整数の形式1・2かつ基本のセッション ID・ファイル名が一致する記録です。
未来の番号・bool・識別情報の不一致は invalid です。status で自動変換しません。
run 形式9は RELEASES[9] = "0.7.x"、形式10は RELEASES[10] = "0.8.x–0.12.x" と表示し、どちらも続けられません。形式10の run の owner_host は、記録の値が既知のホストならそのまま表示します。

レビューは preflight（レビュアーを起動するディレクトリで。Plan はプロジェクト、Implement は確かめ直した実装場所）→ ロックと再確認 → ask_at_limit → packet と PreparedReview の準備・全サイズ検査
→ artifact の stage → 回数加算 → reserve/save → 同じ入力の送信です。
準備はファイルを作らず、超過時に .part や予約を残しません。指示の時刻はロック後の準備時に一度固定し、
実際の制限時間はプロセス起動から測ります。承認のモデル・effort は固定済み設定を reviewer_id で参照します。
PreparedReview は入力のバイト列、引数、作業場所、固定した設定、事前診断をまとめて実行へ渡します。
実行側は入力を読み直したり再準備したりしません。設定の重ね合わせも load_workflow_config の一経路です。

レビュー結果の JSON Schema は、Plan・Implement の各 review.schema.json を原本とし、
両方で `http://json-schema.org/draft-07/schema#` を明示します。
現在の全制約を表せ、Claude CLI 2.1.319 の検証器にも対応する仕様へ揃えます。
原本・プロンプト・CLI のスキーマ引数は同じ定義です。Claude での ASCII 化と minify は
JSON の表現だけを変え、宣言の削除や仕様版の書き換えは行いません。
回答 JSON の schema_version、必須項目、制約、DevFlow 側の結果検査は変えません。
Claude の usage / modelUsage は集計専用です。集計情報の不備で回答を失敗させません。
トップレベルの usage が欠落・オブジェクト以外ならトークン数は unknown です。usage={} は認め、
その内部項目を検査・集計しません。数えるのは modelUsage の各モデルの4項目だけで、
各項目がすべて非負整数（boolを除く）でない場合、空のmodelUsageや複数resultの場合も unknown です。
子の init / result は activity に加えますが主回答の成否には使いません。
assistantの未知contentブロックもother_eventsへ数えます。既知のtext / thinking / redacted_thinkingは数えず、
ツール呼び出しの重複判定と回答の成否は変えません。種類名がない・保存不能なものは既存の(unnamed)集計を使います。
2020-12 固有の機能が必要になった場合は各 CLI の対応を再確認し、仕様変更として検討します。
未対応のキーワードを削って通す処理や、汎用の仕様変換器は追加しません。

ローカル設定も既存のスナップショット除外規則に従います。context_paths で明示した対象外のパスは、
設定読込時の専用検査を増やさず、スナップショット取得時の共通エラー
Requested context file is not in the captured scope で止めます。

## 0.10.0 の Devin ホスト

DevFlow 0.10.0 は Devin CLI を3つめのホストに加えます。`.devin-plugin/plugin.json`（`"platforms": ["local"]`）、
`devin-skills/` の5操作、プラグインのルートの `hooks.json` を使い、`devin plugins install` で入れます。
Devin はルートの `hooks.json` を読むので、Claude のフックは `hooks/claude.json` に移し、
`.claude-plugin/plugin.json` の `hooks` で指します。Claude Code と Devin がどちらも自分で読む `hooks/` の既定のファイルは置きません（`tools/package.py` が確かめます）。

ホストごとの違いは `common/hosts/` の `HOSTS` の表（`Host`）に集めます。router、セッション、通知、Plan の面接は
この表の値だけを読み、ホスト名で分岐しません。新しいホストは、表に1行足し、ネイティブの入力の読み方
（`canonical_payload`）とスキルの探索場所を書けば加えられます。

| 項目 | Claude Code | Codex | Devin |
|---|---|---|---|
| 質問ツール | `AskUserQuestion` | `request_user_input` | `ask_user_question` |
| 操作の接頭辞 | `/devflow:` | `$devflow:` | `/devflow:` |
| プロジェクト | `CLAUDE_PROJECT_DIR` か入力の `cwd` | 入力の `cwd` | `DEVIN_PROJECT_DIR`（入力に `cwd` が無い） |
| スキル本文のパスの展開 | する | しない（入口の文脈で渡す） | しない（入口の文脈で渡す） |
| 質問の照合 | 主会話 | 主会話と turn | 主会話 |
| 面接の読み方 | transcript | 会話API | フックの記録だけ |

Devin の回答は `PostToolUse` の `tool_response.output` の文章（`User answered your questions:` に続く JSON）に
あります。DevFlow は形が厳密に合うときだけ問いごとの選択の配列に直し、合わないときは `outcome=unknown` のまま
回答として使いません。`success: false` か `error` があるときは `failed` です。取り消しや検査の失敗では
`PreToolUse` しか届かないので、`PostToolUse` を作りません。Devin は `PostToolUse` の質問入力に既定値
（問いの `multi_select: false` と選択肢の `description: ""`）を足すので、Pre と Post の照合ではこの2つだけを
既定値で揃えてから比べます。

Devin の会話の記録（`--export` の ATIF）は面接に読みません。Plan の面接は、フックが記録した質問と回答だけから
組み立て（Claude の hooks-only と同じ道）、記録の範囲をその理由とともに残します。Devin の面接スキルの判定は、
Devin の frontmatter（`triggers`、`subagent`、`agent`）を小さな読み手（`plan/interview.py` の
`devin_frontmatter`）で読みます。配布の検査も同じ読み手を使います。

Devin のスキルは許可の規則を文字どおりに照合し、`${PLUGIN_ROOT}` をどこでも展開しないので、
`devin-skills/` は `permissions` も `allowed-tools` も持ちません。ランナーの承認は Devin の標準の承認です。
フックは、失敗しても終了コード 1 で返し、Devin のプロンプトを止めません（2 は止める）。
