# JSON

`--json` prints one document. Fields are added and never renamed or removed within a major version. The texts under `causes`, `verdict`, `result`, `reason`, `notes` and `incomplete` are for people and can change, `code` does not.

## slowtrial why

| Field | Holds |
|---|---|
| `server` | `kind`, `MySQL` or `MariaDB`, and `version` as the server gives it |
| `statement` | What was given: `SELECT`, `UPDATE`, `DELETE`, `INSERT` or `REPLACE` |
| `query` | The query as it is, as a variant |
| `causes` | A list of `code`, `table` (the alias, or null) and `text` |
| `variants` | What was tried, in the order of the letters in the text |
| `best` | The number of the best one in `variants`, from 0, or null when nothing helps |
| `statements` | The `CREATE INDEX` statements of the best one. Empty when it needs no index |
| `double_indexes` | Names of indexes that the new ones make superfluous |
| `prices` | For each table with a new index: `table`, `inserts`, `seconds_before`, `seconds_after` |
| `not_tried` | A list of ideas, each a list of indexes with `table` and `columns` |
| `notes` | What to know before the numbers are believed |
| `incomplete` | What was asked and not measured. The exit code is 3 when it holds something |

A variant:

| Field | Holds |
|---|---|
| `rewrite` | Null, or `changes` (`before` and `after`, with question marks for values), `stricter`, and `query`, which is null without `--show-values` |
| `indexes` | A list of `table`, `columns` and `bytes`, which is null when the size is not known |
| `verdict` | Null with `--dry-run` |
| `reason` | Why the server refused it, or null |
| `result` | How the result compares, or null when it did not run |
| `seconds` | The median of `runs`, or of the single run |
| `runs` | The seconds of every timed run. The run of the query as it is stands at the same place |
| `reading` | `rows_returned`, `rows_read` and `pages_read` of one run, or null |
| `plan` | The tables in the order of the plan: `table`, `access`, `index`, `rows_expected`, `rows_read` |

The codes of causes:

| Code | Means |
|---|---|
| `hidden` | A condition keeps an index on its column from being used |
| `no-index` | No index starts with a column of the conditions |
| `unserved` | A condition that no index can help with, such as one over two columns |
| `not-leading` | The columns are in an index, behind one that is not asked for |
| `after-range` | A column stands in an index behind the one with a range |
| `half` | An index finds the rows, and other conditions are checked one by one |
| `not-chosen` | An index fits and the server does not use it |
| `either` | Conditions joined by `OR` have no index each |
| `order-first` | An index is followed for the order, and drops what does not match |
| `sort` | The rows are sorted because no index has the order |
| `everything` | Every row is asked for |
| `offset` | Rows are read to be skipped |
| `random` | Rows are sorted by a random number |
| `hint` | The query decides which index is used |
| `little-waste` | It reads hardly more than it returns |

## slowtrial log

| Field | Holds |
|---|---|
| `queries` | How many entries were counted |
| `damaged` | How many of them are cut off. Their text is not shown |
| `skipped` | How many pieces of the log are no entry |
| `shapes_in_all` | How many shapes there are, also the ones that `--top` leaves out |
| `shapes` | A list of `query`, `count`, `seconds`, `slowest`, `rows_read` and `rows_returned`. The last two are sums |
