# CleanArch Spec

Python 3.11 以上で、検証可能なドメインモデルを書くためのフレームワークである。ドメインの業務ルールを制約付きの Python で記述し、実装から TLA+ の状態モデルや Z3 の検証条件を生成する。`cleanarch verify` で、レイヤ境界、形式検証、レイヤ別テスト、変異テストを CI にまとめられる。検査器の実行時依存は標準ライブラリであり、CI の開発ツールは uv で管理する。[仕様ガイド](https://github.com/watanko/cleanarch-spec/wiki)

## サンプルを動かす

フレームワークのルートで実行する。配布済みの wheel がある場合は `uv build --wheel` の出力の代わりに使える。

```sh
uv sync --locked
uv build --wheel
uv run --locked cleanarch init ../task-demo --package task_demo
mkdir -p ../task-demo/vendor
cp dist/cleanarch_spec-0.9.0-py3-none-any.whl ../task-demo/vendor/

cd ../task-demo
uv add vendor/cleanarch_spec-0.9.0-py3-none-any.whl
uv run --locked cleanarch verify --require-models --require-proofs --require-tests --require-verification --mutate --test-report quality-tests.json --verification-report verification-report.json
uv run --locked python -m task_demo.bootstrap "仕様を読む" --db tasks.sqlite3
```

生成例では、`application/ports.py` にリポジトリの契約を書き、`bootstrap` が SQLite 実装をユースケースに渡す。ユースケースはドメインの `Task` を作ってポートに渡し、コンソールへの結果には `application/dto.py` の `AddTaskResult` を返す。ユニットテストは同じポートにメモリ上の実装を渡す。

生成された `.github/workflows/quality.yml` は Java 21 をセットアップし、形式検証とレイヤ別のテスト・変異を一つの必須ジョブで実行する。テスト結果、変異、副作用・適合・移行の証跡は Python バージョン別の JSON アーティファクトとして保存する。`uv.lock` と `vendor/` の wheel をリポジトリに含める。GitHub ではブランチルールでジョブの成功をマージ条件に指定できる。[GitHub Actions での uv の使い方](https://docs.astral.sh/uv/guides/integration/github/)

## 厳格プロファイル

| import 元 | import できるローカルの役割 |
| --- | --- |
| `domain` | `domain` |
| `application.dto` | `application.dto` |
| `application.ports` | `domain`、`application.dto`、`application.ports` |
| ユースケース | `domain`、`application.dto`、`application.ports`、ユースケース |
| `adapters` | `application.dto`、ユースケースの型、`adapters` |
| `infrastructure` | `domain`、`application.dto`、`application.ports`、`infrastructure` |
| `bootstrap` | `domain` 以外の全役割 |

この表は Clean Architecture の依存関係のルールに、Python の配置規約を加えたものである。[Robert C. Martin の依存関係のルール](https://www.informit.com/articles/article.aspx?p=2832399)

### モジュールと import

- 配置は指定したソースディレクトリ配下の、`__init__.py` を持つ5層に統一する。パッケージの初期化はドキュメント文字列や `pass` などの不活性な文で構成する。実装と型宣言は同じ `.py` に置く。
- プロジェクト内の依存は、定義元のモジュールから公開シンボルを名前で import する。絶対・相対 import の両方を検査する。再エクスポート、別名、ワイルドカード、非公開シンボル、関数や `TYPE_CHECKING` 分岐に入れた import、同じ層を含む循環を診断する。独立した循環は一度の検査で全て報告する。
- モジュール直下は宣言と不変な定数に揃え、処理は型付き関数に置く。型注釈は `from __future__ import annotations` で遅延評価にする。CLI のメインガードは `bootstrap/__main__.py` に置く。
- import した名前は再束縛せず、宣言済みの型に対する後付けのメソッド設定は構成時の依存注入に置き換える。動的ロード、動的なクラス生成、評価、リフレクションの主要な API を診断する。
- 外部 import と組み込み名は全役割で許可リストを使う。ソース中の説明は docstring に書く。コメント形式に依存するチェッカー固有の抑制ディレクティブも、同じ構文規約で拒否する。[Python の AST リファレンス](https://docs.python.org/3.11/library/ast.html)

### 継承、契約、配線

- 継承を使える宣言は、`application.ports` の直接の `typing.Protocol` と、`domain` の直接の `enum.StrEnum` である。アプリケーション内の具象クラスは `@final` に揃え、合成で組み立てる。Protocol は公開された型付きメソッドと `...` の本体で契約を表す。
- ユースケースの具象クラスは frozen・slots・キーワード専用 dataclass に揃える。依存するポートや不変な設定は非公開フィールドに置く。アダプターとインフラでは、ユースケースの import を型注釈に使い、呼び出す実体は引数で受け取る。
- ユースケースの公開シグネチャは不変な値と `application.dto` の DTO に限定する。DTO は不変フィールドを持つ frozen・slots・キーワード専用 dataclass に揃える。リポジトリ等のポートは、不変値、DTO、ドメイン型を使える。内層のオブジェクトや添字への代入は値の組み立てやポート呼び出しに置き換える。[Python の型ヒントと Protocol](https://docs.python.org/3.11/library/typing.html)

### ドメインの Python 部分言語

- レコードは `@final` と `@dataclass(frozen=True, slots=True, kw_only=True)` を使う。型は `bool`、`bytes`、`int`、`str`、`None`、不変の `tuple`、union、`Literal`、宣言したドメイン型で構成する。初期値は不変リテラルにする。
- 状態の列挙は、重複のない大文字名と文字列値を持つ `@final` な `StrEnum` にする。列挙型をフィールドに持つドメインレコードには `@machine` を付ける。状態遷移は元の値を維持し、新しいモデルを返す。
- 操作は型付きの同期関数かメソッドとして定義する。本体はローカル代入、条件分岐、比較・演算、選択された純粋な組み込み関数と不変値メソッド、値の組み立て、return、`ValueError` または `TypeError` による不変条件の検証で構成する。初期化時の不変条件は `__post_init__(self) -> None` に置く。同一モジュール内の直接・間接再帰は、コンストラクターから不変条件フックに入る経路も含めて診断する。演算子も整数演算と比較などの明示した集合に限定する。

```python
from __future__ import annotations

from dataclasses import dataclass
from typing import final


@final
@dataclass(frozen=True, slots=True, kw_only=True)
class Balance:
    cents: int

    def withdraw(self, cents: int) -> Balance:
        if cents <= 0 or cents > self.cents:
            raise ValueError("Invalid withdrawal.")
        return Balance(cents=self.cents - cents)
```

### 状態遷移の形式検証

`domain` の frozen・slots・キーワード専用 dataclass に `@machine` を付ける。実行時に使う Python メソッドが状態遷移の定義になる。TLA+ の別実装を手で同期する作業は不要である。生成例の `domain/workflow.py` では、試行を記録したタスクだけが完了できる。

| 宣言 | 検査する内容 |
| --- | --- |
| `@machine(bounds=...)` | 状態変数の有限型と整数の範囲。既定は終了を要求するモデル |
| `@staticmethod @initial` | 唯一の初期状態。引数を持たず、全フィールドを指定してレコードを作る |
| `@transition(bounds=..., fair=True)` | 実際の状態更新。ガードによる `ValueError` はその入力を無効とする |
| `@invariant` | 初期状態およびすべての到達可能状態で成立する条件 |
| `@terminal` | 終了状態。すべての公平な実行がいずれ終了し、終了後は業務遷移が無効になる |
| `@progress` | 実行中に繰り返し成立する条件 `[]<>P` |
| `@leads_to(goal="name")` | トリガーが成立するたび、指定した状態述語がいずれ成立する条件 `P ~> Q` |
| `@predicate` | 応答条件などから参照する名前付き状態述語 |
| `@cover` | 述語が成立する具体的な状態に到達できること |

`@machine` は `@final` の下、`@dataclass` の上に置く。状態変数とイベント引数は `bool`、`StrEnum`、上下限を宣言した `int` で構成する。各遷移は、任意個の `if 条件: raise ValueError("...")` と、全フィールドを指定して新しい同型のレコードを返す `return` で書く。述語は型付きの論理式を返す。1 モデルあたりの評価上限は、状態とイベント引数の直積を含めて2万件である。

実行時は初期化と宣言した遷移だけがモデルを構築できる。引数とフィールドは型と範囲を検査する。直接コンストラクターを呼ぶコードは静的検査でも診断する。自由な文字列などのデータは、生成例の `Task.title` と同じようにモデルの外側のレコードに置く。

`cleanarch verify` は確認済みのメソッド本体だけを分離して実行し、宣言したすべての状態と入力から遷移関係を作る。生成した TLA+ を TLC で走査し、型・範囲、不変条件、非終了状態の行き止まり、状態が変わらない業務遷移、終了後の遷移、時間的性質を検査する。Python 側でも到達状態を探索し、TLC の到達状態数と照合する。到達不能な遷移や `@cover`、一度も発火しない応答条件のトリガーもエラーになる。[TLA+ Tools の v1.7.4 リリース](https://github.com/tlaplus/tlaplus/releases/tag/v1.7.4)

Java 11 以上を用意する。TLC v1.7.4 は wheel に同梱し、起動前に SHA-256 を照合する。Java は `CLEANARCH_JAVA`、`JAVA_HOME`、`PATH` の順に解決する。モデルだけを再検証し、生成ファイルを確認する場合は次のコマンドを使う。

```sh
uv run --locked cleanarch model --emit formal-results
```

`formal-results` は既存の親ディレクトリの下に新規作成する。中には `.tla`、`.cfg`、元ソースの行・SHA-256・状態名を記録した `source-map.json`、TLC のログが入る。反例がある場合は、状態名と遷移候補を付けた `counterexample.json` も作る。`cleanarch verify --emit-models DIR` でも出力できる。

`fair=True` は、遷移が継続して有効ならいずれそのイベントが実行されるという弱公平性の仮定である。同一イベントの各引数の実行までは要求しない。常駐型のモデルは `@machine(terminating=False)` を指定し、`@progress` か `@leads_to` を宣言する（注: 証明の範囲は宣言した有限状態、イベント入力、公平性の仮定である）。DB・外部システムとの並行実行や複数モデルの相互作用は、個別モデルの検査の外側にある。

### 関数、決定表、関係、任意長データの証明

`domain` のモジュール直下の関数は、`cleanarch_spec.domain.proof` のデコレーターで検証の対象にできる。既存の厳格プロファイルに加えて、検証器が Python の本体を制御フローと数式に変換する。Z3 の `SAT` は反例または存在証明、`UNSAT` は違反入力が存在しないことを表す。検査ごとに期待する結果を固定し、`unknown`、タイムアウト、変換の対象外の構文はエラーにする。[Z3 の充足可能性と妥当性](https://microsoft.github.io/z3guide/docs/logic/propositional-logic/#satisfiability-and-validity)

| 宣言 | 検証する性質 |
| --- | --- |
| `@contract(requires=..., ensures=...)` | 有効な入力の存在、正常終了、戻り値から参照できる `result` の事後条件 |
| `@decision_table(requires=...)` | 条件の全域性・排他性、各行の到達性、選ばれた戻り値の定義性 |
| `@law(requires=...)` | 実際に bool を返す関数の性質。例として値引額の上限適用を二度行う場合の冪等性 |
| `@equivalent(other=..., requires=...)` | 同じモジュールで定義した二つの関数が、全有効入力に対して同じ値を返すこと |
| `@fold_contract(each=..., invariant=..., ensures=...)` | `tuple[int, ...]` の畳み込みを基底ケース・帰納ステップ・事後条件で証明する。要素数に上限はない |
| `formal/*.als` | Alloy で宣言した関係モデル。指定した有限スコープで、関係の制約と反例を探索する |

関数の型は `int`、`bool`、`StrEnum` を扱う。線形整数演算、定数による乗算、正の定数による `//` と `%`、分岐、局所代入、明示的な `ValueError`、同一モジュールの型付き純粋関数の呼び出しを解析する。前提条件は論理式として検査し、有効入力の外側はその関数の呼び出し元で扱う。決定表は `if 条件: return 値` を並べ、末尾に `raise ValueError("…")` を置く。生成サンプルの `domain/pricing.py` に全宣言の例がある。[Z3 の整数演算](https://microsoft.github.io/z3guide/docs/theories/Arithmetic/)

畳み込みでは、実際の Python 本体を初期化・単一の `for`・戻り値に制限する。仕様の `prefix_sum` と `count` は、それぞれ処理済み要素の数学的な合計と件数である。空の入力で不変条件が成立し、任意の次の要素を処理しても成立することを Z3 で検査する。その不変条件から最終結果の事後条件が従うことも検査する。[帰納法と再帰](https://lean-lang.org/theorem_proving_in_lean4/Induction-and-Recursion/)

Alloy の各 `check` には、同じスコープで充足可能な `run` を用意する。たとえばテナント分離を検査する場合、サンプルは他テナントの委任先と同じテナントの委任先が両方存在する構成を `run` で要求する。Alloy が検証する対象は `.als` に記述した関係モデルである。各コマンドは `for 1` から `for 12` までの明示的な全体スコープを持つ。[Alloy の仕様](https://alloytools.org/spec.html)・[Alloy 6.2.0 のリリース](https://github.com/AlloyTools/org.alloytools.alloy/releases/tag/v6.2.0)

```sh
uv run --locked cleanarch prove --require-proofs --emit proof-results
```

`prove` は Z3 と Alloy を実行する。`verify` はこれらに加えて TLC、Ruff、ty、Semgrep を実行する。生成先の CI はすべての宣言種別を `--require-proofs` で要求する。既存プロジェクトでは `uv add --dev z3-solver==4.15.0.0` を実行する。Alloy 6.2.0 は wheel に同梱し、実行前に SHA-256 を照合する。成果物には `.smt2`、検査結果と反例を記録した JSON、Alloy のスコープとインスタンスが入る。`verify --emit-models DIR` では TLC の成果物も同じディレクトリに出力する。

### 外部依存は層で決まる

第三者ライブラリを直接 import できる層は `infrastructure` である。この層は、標準ライブラリの I/O 系名前空間と第三者パッケージの公開名を使う。外側の実装はポートの型に合わせて値を変換する。

```python
# infrastructure/sqlite_tasks.py
from contextlib import closing
from sqlite3 import connect

# infrastructure/mail/sender.py (インストール済み SDK の例)
from mail_sdk import Client
```

ほかの層は、その役割に許された標準ライブラリと自プロジェクトの公開インターフェースを使う。たとえば、`adapters` の `argparse.ArgumentParser` は通り、同じ場所への `sqlite3.connect` や `mail_sdk.Client` の import には `CA116` が出る。型注釈用の依存にも同じ層ルールを適用する。ドメインは、言語の一部としてフレームワーク組み込みの形式検証マーカーも使える。

v0.4.0 の厳格プロファイルから移行する場合は、`pyproject.toml` の `[tool.cleanarch.infrastructure.stdlib]` と `[tool.cleanarch.infrastructure.third-party]` を削除する。

### CI で検査範囲を固定する

`cleanarch verify` は厳格プロファイルを要求し、AST で検査したソースの同じバイト列を一時ディレクトリに置く。Ruff、ty、Semgrep はこのコピーを固定設定で走査する。プロジェクト側の ignore ファイルやルール除外はスナップショットに含まれない。Semgrep は別の解析器で import の宣言形式を確認し、対象 Python ファイルの件数と走査済みのパスも突き合わせる。外部シンボルの許可を決めるのは上記のプロファイルである。[Ruff の設定](https://docs.astral.sh/ruff/configuration/) · [ty の CLI](https://docs.astral.sh/ty/reference/cli/) · [Semgrep のルール作成方法](https://semgrep.dev/blog/2020/writing-semgrep-rules-a-methodology/)

検査対象は対象ツリーの宣言と静的に識別できる依存・呼び出しである。許可したシンボルが提供する API の動き、ライブラリ内部の動作、業務ルールの意味は、依存レビューとテストで扱う。

## レイヤ別のテストと変異検査

新規プロジェクトは `test-profile = "layered"` で生成する。各レイヤに `test_*.py` を置く。テストからは定義元の公開シンボルを、モジュール直下の絶対 import で参照する。共有ヘルパーにも所属する役割の許可リストを適用する。パッケージ初期化を不活性な宣言に限定し、独自の探索フックと実行スキップをエラーにする。

| テストの配置 | 検査する境界 |
| --- | --- |
| `tests/domain` | ドメインの公開 API。Hypothesis のプロパティまたは状態付きテストが必須 |
| `tests/application` | ユースケースと実際のドメイン。外向きポートは構造的に適合する Fake を注入 |
| `tests/adapters` | 入出力の変換。DTO、実際のユースケース、ポートとドメイン型を使用可能 |
| `tests/infrastructure` | 実装のポート契約。生成例は一時 SQLite への保存結果を照合 |
| `tests/bootstrap` | 実際のエントリーポイントと配線。生成例は CLI を起動 |
| `tests/contracts` | 再利用する `assert_*` 関数。定義した各契約を application と infrastructure の両方から実行 |

外側のテストで外部ライブラリが必要な場合は `[tool.cleanarch.test-allow-external]` にレイヤごとの公開シンボルを `infrastructure = ["example_driver:Connection"]` の形式で追加する。

```sh
uv run --locked cleanarch test
uv run --locked cleanarch mutate --test-report mutations.json
uv run --locked cleanarch verify --require-models --require-proofs --require-tests --require-verification --mutate --test-report quality-tests.json --verification-report verification-report.json
```

`check` は依存と配置を検査する。 `test` は各レイヤを固定の unittest 実行器で起動し、Hypothesis はバージョンと生成設定を固定する。 `verify` はソースとテストの両方に Ruff・ty、ソースに Semgrep と形式検証をかけ、テストを実行する。各レイヤと変異は別プロセス・新規の一時コピーで動く。実行環境から引き継ぐ環境変数は Python と実行ファイルの起動に必要なものに絞る。 [Hypothesis の実行設定](https://hypothesis.readthedocs.io/en/latest/settings.html)

`@machine` がある場合は初期状態から到達できる全状態をたどり、宣言範囲の成功・拒否・述語を Python の公開 API で自動再生する。生成例は、これとは別に、独立した参照モデルと Hypothesis の操作列で業務上の期待を検査する。自動再生の件数は JSON に記録し、変異のテスト検出件数とは分ける。 [Hypothesis の状態付きテスト](https://hypothesis.readthedocs.io/en/latest/stateful.html)

`mutate` は独自の AST ベースの変異器で、比較・論理・加算、対になる決定表の閾値、列挙値、正規化、ポート呼び出し、SQL 書き込み、CLI の既定値・終了コード、データベースの配線を変える。最初にその実装を持つレイヤのテストを実行する。そこで生存したドメインの変異は、該当する Z3/TLC の検査と、対応する型付き関数または有限状態の述語の同値性で判定する。他レイヤでだけ検出できた場合は、担当レイヤの生存として検出元を併記する。

JSON には元のソースとテストのハッシュ、変異の位置、差し替え箇所、検出したテストや証明のログ、取得できた反例を記録する。生存・実行エラー・タイムアウト・判定不能・未実行は失敗にする。既定の変異予算は 200 件で、`--mutation-budget` で増やせる。検査対象は UTF-8 の Python ソースに対して対応する変異演算子が作れる箇所である。

既存プロジェクトでは `uv add --dev hypothesis==6.170.35` を実行し、`profile = "strict"` と `test-profile = "layered"` を設定する。上表のテスト配置に移行し、CI では `--require-tests` でプロファイルを必須にする。

## ユースケースの副作用・適合・リリース互換性

新規プロジェクトには `verification.toml`、`migrations/`、`tests/verification/` を生成する。既存プロジェクトでは同じファイルを追加して適用する。 `verify --require-verification` はマニフェストの消失を検査エラーにする。ユースケースとポート検査だけを試せる小さな生成例は `cleanarch init --basic` で作れる。

| 宣言 | 静的・動的な検査 |
| --- | --- |
| `[ports]`、`[[operations]]` | 公開 application 関数・メソッドとポートの完全な対応。許可するポート呼び出しは型付きの `self` フィールドから直接行う。読み取り専用は書き込みゼロ、単一書き込みは一つ、トランザクションは原子的な書き込みポート一つに限定する。 |
| `[[transactions]]` | SQLite の別接続から実際の永続データを観測する。二つの書き込みの間、commit 前、commit 後に故障を注入し、ロールバックと再送を検査する。同一要求の二接続競合、同じキーへの別ペイロード、別キーも検査する。 |
| `[[conformance]]` | Alloy の名前付き `run` が生成した実インスタンスを使う。XML で関係全体と skolem を取り出し、一時 DB を初期化してユースケースを実行する。許可時は対象行・列の期待更新、拒否時は観測テーブル全体の不変を要求する。 |
| `[migration]` | 前版 SQL チェーンをハッシュで固定し、前版 DB のデータを保持して移行する。新規構築と移行済み DB のスキーマ一致、旧・新経路での書き込み、再実行を検査する。 |
| `[[rules]]` | ルール ID を実装シンボルと検証に結びつける。各 application 操作と各 Z3 証明対象に対応が必要。テストの証跡には指定テストの実行中に対象シンボルが実際に呼ばれたことを使う。TLC モデルの検査済み述語にも結びつけられる。 |

トランザクションのドライバーは `(path, request_id, title, checkpoint) -> str` を受け取る。書き込みの途中・確定前・確定後で `between_writes`、`before_commit`、`after_commit` を呼ぶ。衝突は `ValueError` で返す。 `--mutate` では合成した早期 commit と重複照会の除去が検出されることを要求する。生成例の outbox は、タスクと通知予定を同じ DB に確定するところまでを扱う。 [SQLite のトランザクション](https://www.sqlite.org/lang_transaction.html) · [Transactional outbox](https://docs.aws.amazon.com/prescriptive-guidance/latest/cloud-design-patterns/transactional-outbox.html)

適合検査の `seed(path, instance)` には、Alloy のシグネチャ・関係タプル・skolem が渡る。 `invoke(path, bindings) -> bool` は skolem に束縛された入力で実際の操作を呼ぶ。生成例では同一テナント内の委任あり、他テナントからの委任あり、同一テナント内の委任なしをそれぞれ確認する。検査範囲は宣言した名前付き witness と観測対象のテーブルである。 [Alloy の仕様](https://alloytools.org/spec.html)

マイグレーションは一時 SQLite ファイルに適用し、スクリプトごとにトランザクションと `user_version` を管理する。生成例の旧書き込み経路は前版と同じ `AddTask` と `SQLiteTasks` を使う。互換性の保証範囲は、指定した旧・新ドライバーと移行経路である。結果は `--verification-report` の JSON にルール ID、実行結果、コードと素材のハッシュ付きで記録する。

## CleanArch Gate から移行する

v0.9.0 から、配布名は `cleanarch-spec`、Python の import 名は `cleanarch_spec` となる。既存プロジェクトでは依存関係と `cleanarch_gate` からの import を更新する。CLI は `cleanarch`、設定は `[tool.cleanarch]` を引き続き使う。

wheel を配置したプロジェクトのルートで、依存関係を入れ替える。

```sh
uv remove cleanarch-gate
uv add vendor/cleanarch_spec-0.9.0-py3-none-any.whl
```

たとえば状態遷移の宣言は `from cleanarch_spec.domain.formal import machine, transition` で読み込む。更新した `uv.lock` と wheel をコミットする。

## 既存プロジェクトに導入する

```toml
[tool.cleanarch]
package = "orders"
source-root = "src"
profile = "strict"
```

`source-root` の既定は `src` である。CI から `uv run --locked cleanarch verify` を実行すると、プロファイルの削除や `imports` への変更も検査エラーになる。別プロジェクトの検査は `--project PATH`、`check` の診断の機械処理は `--format json` を使う。形式モデルを必須にするには `require-models = true` を設定し、CI では `verify --require-models --require-proofs` を実行する。

段階的に移行する場合は `profile = "imports"` を使える。v0.2.0 の設定を引き継ぐため、省略時もこのプロファイルになる。このモードは外側から内側への依存と `[tool.cleanarch.allow-external]` の許可リストを検査する。フレームワーク自身は `imports` で検査し、生成先を `strict` で検証する。

| 終了コード | 意味 |
| --- | --- |
| `0` | 検査成功 |
| `1` | 構成・構文・アーキテクチャ違反 |
| `2` | CLI または設定エラー |

| 診断 | 検査する規則 |
| --- | --- |
| `CA001–002` | ソース配置、ファイル形式、Python 構文 |
| `CA101–106` | 依存方向、外部依存、import 解決、動的 import、直接定義、循環 |
| `CA107–109` | 初期化、スタブ、import の配置と名前解決、モジュール直下の宣言 |
| `CA110–112` | 継承、具象クラス、フィールド、Protocol |
| `CA113–117` | リフレクション、グローバル状態、シグネチャ、許可する外部シンボル、型検査回避 |
| `CA118–119` | ユースケースの注入、公開 DTO、非公開フィールド |
| `CA120–122`、`CA124`、`CA130` | ドメインの import、レコード、列挙、型、構文、再帰 |
| `CA125–128` | 役割間依存、ポートの型、レシーバーの束縛、内層のオブジェクトへの書き込み |
| `CA150–153` | 有限モデル宣言、TLC の反例、遷移・到達性・応答条件のカバレッジ、直接構築 |
| `CA160–162` | 証明宣言、Z3 の反例や成立しない存在条件、Alloy の反例や成立しないスコープの前提 |

## ローカルで検査する

```sh
uv sync --locked
uv run --locked ruff format --check
uv run --locked ruff check
uv run --locked ty check --error-on-warning
uv run --locked cleanarch check
uv run --locked python -m unittest discover -s tests -v
```

TLC を起動する回帰テストも実行する場合は、Java を設定して `CLEANARCH_TEST_TLC=1 uv run --locked python -m unittest discover -s tests -v` を使う。GitHub Actions ではこの設定で実行する。

Z3 と Alloy の回帰テストには `CLEANARCH_TEST_PROOFS=1` を指定する。生成先の CI と本体の CI では必要なツールを用意して実行する。
