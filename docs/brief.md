# Brief

| Field | Value |
|---|---|
| Size | tool |
| Blueprint | [cli.md](https://github.com/umpty/handbook/blob/main/blueprints/cli.md) |
| Stack | python |
| Owner | ssl |

## Problem

A query is slow. `EXPLAIN` shows a table of words that few people read with ease, and the advice that follows is a guess: add this index, rewrite that condition. Whether it helps shows after the index is made in production, where it takes room and slows every write. Tools that give advice work by rules, and a rule does not know the version of the server, the amounts in the tables or the customer that owns half of them. Making the index on a copy and measuring gives the answer, but by hand it is an afternoon of work, with a dozen ways to fool yourself: a cache that is warm the second time, one measurement, a rewrite that loses the rows with `NULL`.

## Users

Developers and administrators who look after an application on MySQL or MariaDB. They know SQL and what an index is, and can restore a backup in a container. They do not read query plans every day.

## Prior art

The tools marked as used were run in a container on a shop of a million orders, on MySQL 8.4.13 and MariaDB 11.8.10, with the two queries of the README.

| Tool | Used or read | Gets right | Gets wrong | We take |
|---|---|---|---|---|
| SOAR 0.11 (Xiaomi) | Used, built from its main branch | Reads one query and gives the right index for the second one. Works offline too | Measures nothing. Says that `DATE()` rules every index out, also on MariaDB 11.8, where its own plan shows that the index is used. Offers no rewrite, and gives a query that reads a million rows 90 points. Orders of columns are left to the reader. Explains in Chinese only. No release since 2019 | One query in, one answer out |
| index-digest 1.7 (`indexdigest` on PyPI) | Used | Judges a whole schema, on MySQL and MariaDB. Finds unused and double indexes | Reports that the first query reads the whole table and proposes nothing. Is silent about the second one, because an index is used. Prints the values of queries | Naming the indexes that become double |
| pt-query-digest (Percona Toolkit) | Read, its manual | The best summary of a slow log | Explains nothing, proposes nothing | Shapes of queries, sorted by total time |
| sql-index-advisor 0.1.16 | Read, its manual | Slow log in, statements out, says when it knows too little | By rules. Its own text: review every suggestion | |
| VIDEX 0.1 (ByteDance) | Read, its manual | Virtual indexes without the data | Needs a plugin or a second server. Predicts what the server would choose, and does not measure | |
| RDST (Readyset) | Read, its manual | Watches a server, recommends indexes and rewrites | Sends the text, plan and schema to a language service for its analysis. Reads only, so it cannot try anything | |
| mysql-index-advisor (hemanth777vce), index-copilot (zhoubiao188) | Read, their source text | Make the index on a second database and measure | The first is tied to one table. The second takes queries on one table without `OR`, joins and subqueries. Both MySQL only, study projects without a license or with a web application around them | Alternating with and without |
| Advisors of cloud providers | Read, their manuals | Good, and use the real load | Only on their own servers | |

## What makes this one worth using

Every proposal comes with a measurement on the own data and the own version: the rows and pages read before and after, the time in alternating runs, whether the result is the same, and what it costs in room and writing. A proposal that does not help is shown as such, and when a rewrite makes a new index superfluous, that comes first.

## Stack

Python: the users are developers and the work is glue between a server and a parser that knows the dialect ([stack.md](https://github.com/umpty/handbook/blob/main/stack.md), step 4). Rust was ruled out because `sqlglot` has no equal there for MySQL, and the time is spent in the server.

## Scope

- `slowtrial prepare` marks a database as a copy.
- `slowtrial why` explains one query, tries rewrites and indexes, measures them and names the best. `--index` tries one of your own, `--plan` compares the plan with that of production, `--dry-run` only explains, in which the server can work out parts of a query.
- `slowtrial log` lists the queries in a slow query log by shape, and gives one as an example.
- Text and JSON.

## Non goals

- Changing production, or connecting to it.
- Settings of the server, watching a server, a whole load of queries at once.
- Making or anonymizing the copy.
- How long making the index locks the table: [lockcost](https://github.com/umpty/lockcost) is about that.
- Indexes on expressions, full text and spatial indexes, and rewrites that need another database design.

## Updates

`uv tool install` and `uv tool upgrade` from the `release` branch. The mark in the copy is the only thing stored. A version that cannot read it asks to run `prepare` again.

## Budgets

| Budget | Target | Measured by |
|---|---|---|
| Start, median of `--version` | under 200 ms | `tests/bench.py` |
| A slow log of 200,000 queries | under 30 s | `tests/bench.py` |
| Memory for that log | under 100 MB | `tests/bench.py` |
| A whole answer for a query on 200,000 rows | under 30 s | `tests/bench.py` |

## Entry points

| Input | Defended against |
|---|---|
| Arguments | Parsed into types before anything is read. A password in an address is refused and not repeated |
| The address | Without encryption only addresses in the own network. With it the certificate is checked |
| The database | Nothing happens without the mark. It holds the identity, name, port, data directory and address of the server, and the moment its own table was made, which no dump can carry. A copy of the data files can, on MySQL. A replica, a server with replicas, a member of a group or cluster and a server that is read only are refused, also when the mark is there. What cannot be seen is refused too, unless `--allow-unknown` is given |
| The query | Up to 1 MiB and one statement. Read by a lexer of our own that follows the server. Comments that the server runs, `INTO`, locks, waits, functions from a library, names of functions outside of ASCII, tables of engines that are not on a short list and queries that the `sql_mode` of the server reads otherwise are refused. Stored functions are refused unless `--run-functions` is given, also behind views. Everything runs in a transaction that is read only, which stops writes to tables and sequences |
| Names and values in the output | Control characters and characters that hide themselves are written out. Values are shown as `?`, also in messages of the server |
| A slow log | Read line by line. A line in a query that looks like a new entry is not believed. What is cut off is counted and its text is not shown |
| A plan of production | Read as a table and only compared |
| Signals and crashes | The query is ended in the server and the indexes are removed, which no first signal interrupts. The next run removes what is left after `kill -9` |

Out of scope: a server that lies about its version or its counters, a user who types the name of production to confirm that it is a copy, a replica that is not connected at that moment, a clone of the data files or of a whole machine that has the names and the address of the first, and what a stored function does after `--run-functions`.

## Choices

- **Reading before time.** The number of rows and pages is the same in every run, and time is not. So a variant is only timed when it reads less, and only called faster when it also takes less time in a rank test that a few disturbed runs do not decide.
- **Pages next to rows.** An index that holds every column reads as many rows and far fewer pages. By rows alone it would seem useless.
- **Hidden indexes.** `INVISIBLE` and `IGNORED` switch an index on and off in milliseconds, so that the variants can take turns.
- **A rewrite is a replacement in the text.** The rest of the query stays letter by letter what it was. Its result is compared with the original as a set with counts, without `LIMIT`, because the first ten rows can be the same by chance. Only floating point numbers may differ, in the last digits.
- **An index cannot be wrong.** The server gives a right answer with any index. When it is another one, the query leaves it open or a sum is rounded otherwise. That is shown and is no reason against the index.
- **Only rewrites that can be reasoned.** Every one has the same result for each real date, number and text. The exceptions are found only when the copy holds such a value: a date with a zero in it such as `1985-00-00`, and letters that `LOWER` and the collation see differently, such as the sign for kelvin. A number that is compared with text is another matter, and is marked.
- **Many rows stay in the server.** Above 10,000 rows the time to send them would hide what an index changes, so the server throws them away.

## Deviations

- **No shell completions and no manual page.** `uv tool install` has no place for them.
- **`why` exits 0 when nothing helps.** It answers a question and is no check. It exits 3 when something was not measured.

## Done

- Thousands of rewrites made by chance give the same rows as the original, on every version in the README.
- Every recommended statement can be carried out, and the server then counts fewer rows by its own numbers.
- The definition and checksum of every table are the same before and after each run, also after Ctrl-C. The place of an index that the server made for a foreign key is the one exception.
- A server without the mark, one that got it from a dump, a replica, a server with a replica, a member of a replication group and a Galera node are refused, and so is one where that cannot be seen.
- Random texts that the server takes as a query with `INTO` are all refused.
- Values that are marked do not show up in any output or message.
- Every option, exit code and JSON field is documented and tested.
