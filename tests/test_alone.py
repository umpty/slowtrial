"""Servers that do not stand alone, each a real one."""

import re
import subprocess
import time
from collections.abc import Iterator

import pytest
from tests.conftest import IMAGES, need_docker
from tests.lab import Lab, docker, run

GROUP = "8a94f357-aab4-11df-86ab-c80aa9429562"
LIMITED = "limited-password"


@pytest.fixture(params=IMAGES)
def image(request: pytest.FixtureRequest) -> str:
    need_docker()
    return str(request.param)


@pytest.fixture
def network() -> Iterator[str]:
    need_docker()
    name = docker("network", "create", "--subnet", "10.213.77.0/24", "slowtrial-test-alone")
    yield name
    docker("network", "rm", name)


def tried(lab: Lab, *arguments: str, user: str = "root") -> tuple[int, str]:
    """Marks the database, runs a query, and gives what came first of a refusal or an answer."""
    settings = {
        "SLOWTRIAL_COPY": lab.address.replace("root@", f"{user}@"),
        "SLOWTRIAL_PASSWORD": lab.password if user == "root" else LIMITED,
    }
    marked = run("prepare", "--confirm", "shop", *arguments, settings=settings)
    if marked.returncode:
        return marked.returncode, marked.stderr
    asked = run("why", *arguments, "-", given="SELECT 1", settings=settings)
    return asked.returncode, asked.stdout + asked.stderr


def has_mark(lab: Lab) -> bool:
    return bool(lab.ask("SHOW TABLES LIKE 'slowtrial_copy'"))


def test_a_member_of_a_replication_group_is_refused(image: str) -> None:
    if "mariadb" in image:
        pytest.skip("MariaDB has Galera")
    with Lab(image, "--server-id=1", "--gtid-mode=ON", "--enforce-gtid-consistency=ON") as lab:
        lab.ask("INSTALL PLUGIN group_replication SONAME 'group_replication.so'")
        assert tried(lab)[0] == 0
        lab.ask("DROP TABLE slowtrial_copy")
        lab.ask(
            f"SET GLOBAL group_replication_group_name = '{GROUP}'",
            "SET GLOBAL group_replication_local_address = '127.0.0.1:33061'",
            "SET GLOBAL group_replication_communication_stack = 'XCOM'",
            "SET GLOBAL group_replication_bootstrap_group = ON",
            "START GROUP_REPLICATION",
        )
        while lab.ask("SELECT @@GLOBAL.super_read_only")[0][0]:
            time.sleep(0.2)
        if lab.number >= (8, 4):
            lab.ask("SET GLOBAL sql_generate_invisible_primary_key = ON")
        code, said = tried(lab)
        assert (code, "part of a replication group" in said) == (1, True), said
        assert tried(lab, "--allow-unknown")[0] == 1
        assert not has_mark(lab)
        lab.ask(
            f"CREATE USER limited IDENTIFIED BY '{LIMITED}'",
            "GRANT ALL ON shop.* TO limited",
        )
        code, said = tried(lab, user="limited")
        assert (code, "GRANT SELECT ON performance_schema.* TO 'limited'@'%'" in said) == (1, True)
        assert not has_mark(lab)


def test_a_node_of_a_cluster_is_refused(image: str) -> None:
    if "mariadb" not in image:
        pytest.skip("only MariaDB brings Galera along")
    with Lab(
        image,
        "--wsrep-on=ON",
        "--wsrep-provider=/usr/lib/galera/libgalera_smm.so",
        "--wsrep-cluster-address=gcomm://",
        "--binlog-format=ROW",
        "--innodb-autoinc-lock-mode=2",
        "--wsrep-new-cluster",
    ) as lab:
        assert lab.ask("SHOW STATUS LIKE 'wsrep_cluster_status'")[0][1] == "Primary"
        code, said = tried(lab, "--allow-unknown")
        assert (code, "part of a Galera cluster" in said) == (1, True), said
        lab.ask("SET GLOBAL wsrep_on = OFF")
        code, said = tried(lab, "--allow-unknown")
        assert (code, "part of a Galera cluster" in said) == (1, True), said
        assert not has_mark(lab)


def test_a_replica_is_refused_and_so_is_one_that_cannot_be_seen(image: str) -> None:
    with Lab(image, "--server-id=2") as lab:
        lab.ask(
            f"CREATE USER limited IDENTIFIED BY '{LIMITED}'",
            "GRANT ALL ON shop.* TO limited",
        )
        code, said = tried(lab, user="limited")
        assert code == 1
        assert said.count("whether the server is a replica") == 1
        assert "whether other servers replicate from this one" in said
        assert "SQL syntax" not in said
        assert not has_mark(lab)
        code, answer = tried(lab, "--allow-unknown", user="limited")
        assert (code, "Note: not known whether the server is a replica" in answer) == (0, True)
        without = run(
            "why",
            "-",
            given="SELECT 1",
            settings={
                "SLOWTRIAL_COPY": lab.address.replace("root@", "limited@"),
                "SLOWTRIAL_PASSWORD": LIMITED,
            },
        )
        assert without.returncode == 1
        assert "--allow-unknown" in without.stderr
        lab.ask(re.findall(r"GRANT .+? TO '\w+'@'%'", said)[0])
        assert tried(lab, user="limited")[0] == 0
        name = " 'far'" if lab.is_mariadb else ""
        words = "MASTER"
        if not lab.is_mariadb and lab.number >= (8, 4):
            words = "REPLICATION SOURCE"
        fields = "SOURCE" if words != "MASTER" else "MASTER"
        lab.ask(
            f"CHANGE {words}{name} TO {fields}_HOST = '127.0.0.9', {fields}_USER = 'nobody'",
        )
        code, said = tried(lab, "--allow-unknown")
        assert (code, "a replica of another one" in said) == (1, True), said


def test_the_mark_stays_behind_when_a_backup_is_loaded(image: str, network: str) -> None:
    """The new server has the same name and address, as the first container of two hosts can."""
    same = ("--network", network, "--ip", "10.213.77.9", "--hostname", "same")
    dump = "mariadb-dump" if "mariadb" in image else "mysqldump"
    client = "mariadb" if "mariadb" in image else "mysql"
    login = 'MYSQL_PWD="$MYSQL_ROOT_PASSWORD"'
    with Lab(image, container=same) as first:
        assert tried(first)[0] == 0
        docker("restart", "--time", "60", first.container)
        first.find()
        code, said = first_try(first)
        assert code == 0, said
        backup = subprocess.run(
            ["docker", "exec", first.container, "sh", "-c", f"{login} exec {dump} -uroot shop"],
            check=True,
            capture_output=True,
            timeout=300,
        ).stdout
        assert b"slowtrial_copy" in backup
    with Lab(image, container=same) as second:
        loading = ["docker", "exec", "-i", second.container, "sh", "-c"]
        subprocess.run(
            [*loading, f"{login} exec {client} -uroot shop"],
            check=True,
            input=backup,
            timeout=300,
        )
        assert has_mark(second)
        code, said = first_try(second)
        assert (code, "before a dump was loaded" in said) == (1, True), said


def first_try(lab: Lab) -> tuple[int, str]:
    asked = lab.run("why", "-", given="SELECT 1")
    return asked.returncode, asked.stdout + asked.stderr


def test_every_kind_of_read_only_is_refused(image: str) -> None:
    with Lab(image) as lab:
        kinds = ["1"]
        if lab.is_mariadb and lab.number >= (12, 1):
            kinds += ["'NO_LOCK'", "'NO_LOCK_NO_ADMIN'"]
        for one in kinds:
            lab.ask(f"SET GLOBAL read_only = {one}")
            code, said = tried(lab, "--allow-unknown")
            assert (code, "the server is read only" in said) == (1, True), said
