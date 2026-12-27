<img src=".github/logo.svg" width="72" height="72" alt="">

# slowtrial

Explains why a MySQL or MariaDB query is slow and proves on a copy whether an index helps.

Not released yet.

## Install and update

```sh
uv tool install git+https://github.com/umpty/slowtrial@release
uv tool upgrade slowtrial
```

[uv](https://docs.astral.sh/uv/) 0.13.7 or newer brings the right Python with it.

## Usage

It needs a copy of the database with real amounts of data, on the same version of the server as production: a restored backup on another machine or in a container. Tell it once that this is a copy:

```sh
export SLOWTRIAL_PASSWORD='...'
export SLOWTRIAL_COPY=mysql://root@127.0.0.1:3307/shop
slowtrial prepare
```

Then give it a query:

```sh
slowtrial why query.sql
```

```
MySQL 8.4.13, shop on 127.0.0.1:3307
Reads 1,000,002 rows to return 2, in 1.13 s
  orders  about 1,000,000 rows, the whole index created

Because
  it follows index created (created_at) for the order, and drops every row that does not match on the way

Tried on the copy, 10 runs each, in turn
     as it is                                               1.13 s  1,000,002 rows  4,002,159 pages
  A  index orders (customer_id, status, created_at)         0.7 ms          3 rows         29 pages  faster
  B  index orders (customer_id, status)                     0.6 ms          3 rows         18 pages  faster
  C  index orders (customer_id, status, created_at, total)  0.7 ms          3 rows         10 pages  faster

Best: A
  CREATE INDEX `customer_id_status_created_at` ON `orders` (`customer_id`, `status`, `created_at`);
    takes 27 MiB
    10,000 inserts into an empty copy of orders take 74 ms instead of 53 ms
```

Often no index is needed at all. For `WHERE DATE(created_at) = '2025-09-17'`:

```
Because
  DATE(created_at) = ? hides orders.created_at from index created (created_at)

Tried on the copy, 29 runs each, in turn
     as it is                                    0.11 s  1,000,003 rows  4,259 pages
  A  rewrite                                     5.2 ms      1,374 rows  5,505 pages  faster, same result
  B  rewrite + index orders (created_at, total)  4.7 ms      1,374 rows     27 pages  faster, same result

Best: A
  SELECT id, total FROM orders WHERE created_at >= ? AND created_at < ? + INTERVAL 1 DAY
  no new index needed
```

MariaDB sees through `DATE()` by itself since 11.1. There the same query is not called slow, because everything is measured on your server and nothing is taken from a list of rules.

Which query to start with is in the slow query log:

```sh
slowtrial log mysql-slow.log
slowtrial log --example 1 mysql-slow.log | slowtrial why -
```

More examples:

```sh
slowtrial why --index 'orders(customer_id, total DESC)' query.sql
slowtrial why --all --show-values query.sql
slowtrial why --plan production.txt query.sql
slowtrial why --json query.sql
```

`--plan` takes what `mysql --batch --execute "EXPLAIN ..."` prints in production, and says where the copy behaves otherwise. `slowtrial why --help` describes every option, and [docs/json.md](docs/json.md) the JSON output.

### How to read it

- **Rows** are what the server counts while it reads, lookups and temporary tables included. **Pages** are visits to pages of 16 KiB: a page can be visited many times.
- **Faster** means less reading and less time. A gain in time alone is not believed, because time depends on the cache and on the neighbours.
- The best one is the cheapest that comes near the fastest: no index before a new index, and a small index before one that holds every column.
- It is tried with the values in the query. Another customer can have a hundred times as many orders, so try a second query when your data is uneven.
- A sum of `DOUBLE` or `FLOAT` can differ in the last digits when the rows are read in another order. That is named and counts as the same result.
- When the query reads its answer from an index already, or asks for every row, it says so and has nothing to try.

### What makes it safe

- It works only in a database that `prepare` marked as a copy. The mark holds for this one server at this address. After a dump with the mark in it is loaded, there or elsewhere, `prepare` has to be run again. A copy of the data files on MySQL keeps the mark when the host name, port, data directory and address are the same too.
- A replica, a server with connected replicas, a member of a replication group, Galera or NDB cluster and a server that is read only are refused. Where a privilege is missing to see that, it is refused too, with the `GRANT` that shows it. `--allow-unknown` goes past what cannot be seen, and never past what was found.
- The query runs in a transaction that cannot write to tables. `UPDATE`, `DELETE` and `INSERT ... SELECT` are turned into the query that reads the same rows. What such a transaction does not stop is refused before anything runs: `INTO`, locks, waits, functions from a library and tables of other engines than InnoDB, MyISAM, Aria and MEMORY, such as `MERGE` and `FEDERATED`.
- A stored function can change settings and write files, and MariaDB can call it while it only explains. So a query that calls one is refused, also through a view and with `--dry-run`. `--run-functions` allows it.
- Indexes are made hidden, shown only for their own runs and removed at the end, also after Ctrl-C and when the terminal closes. What `kill -9` leaves is removed by the next run. Their names start with `slowtrial_`. A signal during the removal waits for it. A second one, later than a second after the first, ends the program at once and names what may be left. Nothing of it goes into the binary log where the account may prevent that, and otherwise a note says so. What cannot be removed, because another session holds the table, is named with the statement that removes it.
- One thing changes for good: an index that the server made by itself for a foreign key moves to the end of the list of indexes, when a new one could take its place. The output names it.
- Values in queries and logs are shown as `?`, unless you ask for them with `--show-values` or `--example`.
- `mysql://` goes to the own network only and does not check who answers. `mysqls://user@host/database?ca=/path/ca.pem` checks the certificate.

### Servers

Tested on MySQL 8.0, 8.4, 9.7 and 26.10, Percona Server 8.4, and MariaDB 10.6, 10.11, 11.4, 11.8, 12.3 and 13.1. Older ones cannot hide an index and are refused.

It needs all rights on the database of the copy. To see that the server stands alone it needs `PROCESS`, and `REPLICATION CLIENT` on MySQL or `REPLICA MONITOR` on MariaDB. `SELECT` on `mysql` lets it tell the size of an index.

## Development

```sh
make check
```

See [CONTRIBUTING.md](CONTRIBUTING.md).

## License

[MIT](LICENSE)
