import re
from pathlib import Path

import click
import pytest
from ruamel.yaml.comments import CommentedMap, CommentedSeq

from localghost.generator import (
    Candidate,
    choose_port,
    create_override,
    extend_override,
    load_override,
    rank_services,
    render_override,
    validate_project_name,
    validate_project_name_value,
    write_extended,
    write_new,
)


def candidate(
    name: str = "web", ports: tuple[int, ...] = (8000,)
) -> Candidate:
    return Candidate(
        name=name,
        service={"networks": {"default": None}},
        ports=ports,
        score=0,
    )


@pytest.mark.parametrize(
    "project_name", ["project", "project-2", "2project", "a" * 63]
)
def test_dns_safe_project_names_are_accepted(project_name: str) -> None:
    validate_project_name_value(project_name)
    assert validate_project_name({"name": project_name}) == project_name


@pytest.mark.parametrize(
    "project_name", ["", "Project", "project_name", "-project", "project-", "a" * 64]
)
def test_unsafe_project_names_are_rejected(project_name: str) -> None:
    with pytest.raises(click.ClickException, match="COMPOSE_PROJECT_NAME"):
        validate_project_name_value(project_name)


def test_ranking_prefers_project_and_web_names_over_infrastructure() -> None:
    model = {
        "services": {
            "redis": {"expose": [6379]},
            "api": {"expose": [5000]},
            "shop": {"expose": [9000]},
            "background-web": {"expose": [8080]},
        }
    }

    ranked = rank_services(model, "shop")

    assert [item.name for item in ranked] == [
        "shop",
        "api",
        "background-web",
        "redis",
    ]


def test_ranking_rejects_a_project_without_services() -> None:
    with pytest.raises(click.ClickException, match="defines no services"):
        rank_services({"services": {}}, "project")


@pytest.mark.parametrize(
    ("ports", "requested", "expected"),
    [
        ((9000,), None, 9000),
        ((9000,), 7000, 7000),
        ((3000, 8000), None, 8000),
        ((7000, 9000), None, None),
        ((), None, None),
    ],
)
def test_port_selection_only_guesses_when_the_choice_is_clear(
    ports: tuple[int, ...], requested: int | None, expected: int | None
) -> None:
    assert choose_port(candidate(ports=ports), requested) == expected


def test_new_override_preserves_service_networks_and_uses_dynamic_names() -> None:
    selected = Candidate(
        name="Web.API",
        service={"networks": {"backend": None, "localghost": None}},
        ports=(8080,),
        score=0,
    )

    rendered = render_override(create_override("shop", selected, 8080))

    assert "backend:" in rendered
    assert rendered.count("localghost:") == 2
    assert "${COMPOSE_PROJECT_NAME}-web-api.rule" in rendered
    assert "Host(`${COMPOSE_PROJECT_NAME}.localhost`)" in rendered


@pytest.mark.parametrize("collection_type", ["sequence", "mapping"])
def test_existing_override_collections_are_extended_in_place(
    collection_type: str,
) -> None:
    if collection_type == "sequence":
        networks = CommentedSeq(["default"])
        labels = CommentedSeq(["keep=this"])
    else:
        networks = CommentedMap({"default": None})
        labels = CommentedMap({"keep": "this"})
    document = CommentedMap(
        {
            "services": CommentedMap(
                {"web": CommentedMap({"networks": networks, "labels": labels})}
            )
        }
    )
    model = {
        "services": {"web": {"labels": {"keep": "this"}}},
        "networks": {},
    }

    assert extend_override(document, model, "shop", candidate(), 8000) is True
    rendered = render_override(document)
    assert "keep" in rendered
    assert "localghost" in rendered
    assert "loadbalancer.server.port" in rendered


def test_an_empty_override_is_extended_safely() -> None:
    document = CommentedMap()

    assert extend_override(document, {}, "shop", candidate(), 8000) is True

    rendered = render_override(document)
    assert "web:" in rendered
    assert "localghost:" in rendered
    assert "loadbalancer.server.port=8000" in rendered


def test_extending_a_complete_override_is_idempotent() -> None:
    document = create_override("shop", candidate(), 8000)
    model = {
        "networks": {"localghost": {"external": True}},
        "services": {
            "web": {
                "labels": {
                    "traefik.enable": "true",
                    "traefik.docker.network": "localghost",
                    "traefik.http.routers.shop-web.entrypoints": "web",
                        "traefik.http.routers.shop-web.rule": "Host(`shop.localhost`)",
                        "traefik.http.routers.shop-web.service": "shop-web",
                        "traefik.http.routers.shop-web-secure.entrypoints": (
                            "websecure"
                        ),
                        "traefik.http.routers.shop-web-secure.rule": (
                            "Host(`shop.localhost`)"
                        ),
                        "traefik.http.routers.shop-web-secure.service": "shop-web",
                        "traefik.http.routers.shop-web-secure.tls": "true",
                        (
                            "traefik.http.services.shop-web."
                            "loadbalancer.server.port"
                        ): "8000",
                }
            }
        },
    }

    assert extend_override(document, model, "shop", candidate(), 8000) is False


@pytest.mark.parametrize(
    ("model", "message"),
    [
        (
            {"networks": {"localghost": {"external": False}}},
            "network is not external",
        ),
        (
            {
                "networks": {
                    "localghost": {"external": True, "name": "another-network"}
                }
            },
            "does not use the fixed name",
        ),
        (
            {
                "services": {
                    "web": {
                        "labels": {
                            (
                                "traefik.http.services.shop-web."
                                "loadbalancer.server.port"
                            ): "9000"
                        }
                    }
                }
            },
            "conflicts with the generated value",
        ),
        (
            {
                "services": {
                    "web": {
                        "labels": {
                            "traefik.http.routers.somewhere-else.rule": (
                                "Host(`shop.localhost`)"
                            )
                        }
                    }
                }
            },
            "already uses",
        ),
        (
            {
                "services": {
                    "worker": {
                        "labels": {
                            "traefik.http.routers.shop-web.rule": (
                                "Host(`shop.localhost`)"
                            )
                        }
                    }
                }
            },
            "already defined for service 'worker'",
        ),
        (
            {
                "services": {
                    "worker": {
                        "labels": {
                            "traefik.http.routers.shop-web.middlewares": "auth"
                        }
                    }
                }
            },
            "already defined for service 'worker'",
        ),
    ],
)
def test_extension_refuses_semantic_collisions(
    model: dict, message: str
) -> None:
    with pytest.raises(click.ClickException, match=message):
        extend_override(CommentedMap(), model, "shop", candidate(), 8000)


@pytest.mark.parametrize(
    ("document", "message"),
    [
        (CommentedMap({"services": CommentedSeq()}), "services.*mapping"),
        (
            CommentedMap({"services": CommentedMap({"web": "invalid"})}),
            "service 'web'.*mapping",
        ),
        (
            CommentedMap(
                {
                    "services": CommentedMap(
                        {"web": CommentedMap({"networks": "invalid"})}
                    )
                }
            ),
            "networks.*cannot be extended",
        ),
        (
            CommentedMap(
                {
                    "services": CommentedMap(
                        {"web": CommentedMap({"labels": "invalid"})}
                    )
                }
            ),
            "labels.*cannot be extended",
        ),
        (
            CommentedMap(
                {
                    "services": CommentedMap(
                        {
                            "other": "invalid",
                        }
                    )
                }
            ),
            "service 'other'.*mapping",
        ),
        (
            CommentedMap(
                {
                    "services": CommentedMap(
                        {
                            "other": CommentedMap(
                                {"labels": CommentedSeq([CommentedMap()])}
                            ),
                        }
                    )
                }
            ),
            "label sequences.*only strings",
        ),
        (CommentedMap({"networks": CommentedSeq()}), "networks.*mapping"),
    ],
)
def test_extension_refuses_structurally_unsafe_documents(
    document: CommentedMap, message: str
) -> None:
    with pytest.raises(click.ClickException, match=message):
        extend_override(document, {}, "shop", candidate(), 8000)


@pytest.mark.parametrize(
    ("document", "message"),
    [
        (
            CommentedMap(
                {
                    "networks": CommentedMap(
                        {"localghost": CommentedMap({"external": False})}
                    )
                }
            ),
            "network is not external",
        ),
        (
            CommentedMap(
                {
                    "services": CommentedMap(
                        {
                            "web": CommentedMap(
                                {
                                    "labels": CommentedMap(
                                        {
                                            "traefik.http.services.shop-web."
                                            "loadbalancer.server.port": "9000"
                                        }
                                    )
                                }
                            )
                        }
                    )
                }
            ),
            "conflicts with the generated value",
        ),
        (
            CommentedMap(
                {
                    "services": CommentedMap(
                        {
                            "worker": CommentedMap(
                                {
                                    "labels": CommentedSeq(
                                        [
                                            "traefik.http.routers.other.rule="
                                            "Host(`${COMPOSE_PROJECT_NAME}.localhost`)"
                                        ]
                                    )
                                }
                            )
                        }
                    )
                }
            ),
            "already uses",
        ),
    ],
)
def test_extension_refuses_collisions_in_the_unresolved_document(
    document: CommentedMap, message: str
) -> None:
    with pytest.raises(click.ClickException, match=message):
        extend_override(document, {}, "shop", candidate(), 8000)


def test_load_override_requires_a_yaml_mapping(tmp_path: Path) -> None:
    override = tmp_path / "compose.override.yaml"
    override.write_text("- not\n- a\n- mapping\n", encoding="utf-8")

    with pytest.raises(click.ClickException, match="YAML mapping"):
        load_override(override)


def test_load_override_reports_invalid_yaml(tmp_path: Path) -> None:
    override = tmp_path / "compose.override.yaml"
    override.write_text("services: [\n", encoding="utf-8")

    with pytest.raises(click.ClickException, match="not valid YAML"):
        load_override(override)


@pytest.mark.parametrize(
    "text",
    [
        "services:\n  web:\n    environment:\n      BUILD: 2024-13-01\n",
        "services:\n  web: &web\n    <<: *web\n",
        "services:\n? web:\n    image: nginx\n",
    ],
    ids=["a month that does not exist", "a merge of itself", "a mapping as a key"],
)
def test_load_override_reports_yaml_the_reader_fails_on(
    tmp_path: Path, text: str
) -> None:
    """ruamel answers these with a ValueError, an AttributeError and a
    TypeError of its own instead of a YAMLError."""
    override = tmp_path / "compose.override.yaml"
    override.write_text(text, encoding="utf-8")

    with pytest.raises(click.ClickException, match="cannot be extended safely"):
        load_override(override)


@pytest.mark.parametrize(
    "text",
    [
        "%YAML 1.1\n---\nservices:\n  web:\n    environment:\n      y: 0755\n",
        "%TAG !e! tag:example.com,2000:\n---\nx-size: !e!small 1\n",
    ],
)
def test_load_override_refuses_directives_it_would_lose(
    tmp_path: Path, text: str
) -> None:
    """ruamel reads by these directives and then writes the file without them:
    `y: 0755` came back as `true: 0o755`, and `!e!small` meant nothing."""
    override = tmp_path / "compose.override.yaml"
    override.write_text(text, encoding="utf-8")

    with pytest.raises(click.ClickException, match="write it without the directive"):
        load_override(override)


def test_load_override_reports_read_errors(tmp_path: Path) -> None:
    override = tmp_path / "missing.yaml"

    with pytest.raises(click.ClickException, match="could not read"):
        load_override(override)


def test_new_writes_refuse_to_overwrite_a_racing_file(tmp_path: Path) -> None:
    override = tmp_path / "compose.override.yaml"
    override.write_text("keep\n", encoding="utf-8")

    with pytest.raises(click.ClickException, match="refusing to overwrite"):
        write_new(override, CommentedMap({"services": CommentedMap()}))

    assert override.read_text(encoding="utf-8") == "keep\n"


def test_new_writes_report_output_errors(tmp_path: Path) -> None:
    override = tmp_path / "missing" / "compose.override.yaml"

    with pytest.raises(click.ClickException, match="could not write"):
        write_new(override, CommentedMap({"services": CommentedMap()}))


def test_extended_writes_use_numbered_non_destructive_backups(tmp_path: Path) -> None:
    override = tmp_path / "compose.override.yaml"
    override.write_text("# original\nservices: {}\n", encoding="utf-8")
    override.chmod(0o640)
    override.with_name("compose.override.yaml.bak").write_text(
        "first backup\n", encoding="utf-8"
    )

    backup = write_extended(override, CommentedMap({"services": CommentedMap()}))

    assert backup.name == "compose.override.yaml.bak.1"
    assert backup.read_text(encoding="utf-8") == "# original\nservices: {}\n"
    assert override.read_text(encoding="utf-8") == "services: {}\n"
    assert override.stat().st_mode & 0o777 == 0o640


@pytest.mark.parametrize("line_end", ["\n", "\r\n"])
def test_an_extended_override_keeps_its_line_ends(
    tmp_path: Path, line_end: str
) -> None:
    override = tmp_path / "compose.override.yaml"
    original = """\
services:
  worker:
    # in the shell
    command: |
      first

      second
"""
    override.write_text(original, encoding="utf-8", newline=line_end)

    document = load_override(override)
    assert extend_override(document, {}, "shop", candidate(), 8000) is True
    write_extended(override, document)

    written = override.read_bytes()
    assert written.startswith(original.replace("\n", line_end).encode())
    assert written.count(line_end.encode()) == written.count(b"\n")


def test_extended_writes_refuse_to_replace_symlinks(tmp_path: Path) -> None:
    target = tmp_path / "target.yaml"
    target.write_text("keep\n", encoding="utf-8")
    override = tmp_path / "compose.override.yaml"
    override.symlink_to(target)

    with pytest.raises(click.ClickException, match="refusing to replace symlink"):
        write_extended(override, CommentedMap({"services": CommentedMap()}))

    assert override.is_symlink()
    assert target.read_text(encoding="utf-8") == "keep\n"


def test_extending_leaves_long_untouched_lines_byte_identical(tmp_path: Path) -> None:
    """ruamel wraps at 80 columns by default, so `--extend` used to refold
    long lines in services it never touched. The rewrap parsed back to the
    same value, but it put churn -- and trailing whitespace -- into the diff
    a reviewer reads, in a service localghost has no business editing."""
    long_line = (
        "      - --providers.docker.defaultrule=Host(`{{ index .Labels "
        '"com.docker.compose.project" }}.localhost`)'
    )
    original = "services:\n  proxy:\n    command:\n" + long_line + "\n"
    override = tmp_path / "compose.override.yaml"
    override.write_text(original, encoding="utf-8")

    document = load_override(override)
    assert extend_override(document, {}, "shop", candidate(), 8000) is True
    write_extended(override, document)

    written = override.read_text(encoding="utf-8")
    assert long_line in written.splitlines(keepends=False)
    assert "loadbalancer.server.port=8000" in written


SHARED_BLOCKS = {
    "a list of labels": """\
services:
  web:
    labels: &common
      - com.example.team=red  # who to ask
  worker:
    labels: *common
""",
    "a mapping of labels": """\
services:
  worker:
    labels: &common
      com.example.team: red  # who to ask
  web:
    labels: *common
""",
    "a list of networks": """\
services:
  web:
    networks: &both [default, backend]
    labels: [com.example.team=red]
  worker:
    networks: *both
""",
    "a mapping of networks": """\
services:
  worker:
    networks: &both
      default: {}
      backend: {aliases: [jobs]}
  web:
    networks: *both
    labels: [com.example.team=red]
""",
    "a list with comments around its anchor": """\
services:
  web:
    # above
    labels: &common  # who to ask
      # the usual
      - com.example.team=red
      # and that's it
  worker:
    labels: *common  # as above
""",
    "a base that both merge": """\
x-base: &base
  restart: unless-stopped
  networks: [default, backend]
  labels:
    com.example.team: red  # who to ask
services:
  web:
    <<: *base
  worker:
    <<: *base
""",
    "labels that another one merges": """\
services:
  web:
    labels: &common
      com.example.team: red  # who to ask
  worker:
    labels:
      <<: *common
      com.example.role: jobs
""",
    "the service, but not what is added to": """\
services:
  web: &web
    build: .
    labels: [com.example.team=red]
  worker:
    <<: *web
    labels: [com.example.team=blue]
    networks: [backend]
""",
}


@pytest.mark.parametrize("original", SHARED_BLOCKS.values(), ids=SHARED_BLOCKS)
def test_only_the_chosen_service_gets_the_route(tmp_path: Path, original: str) -> None:
    override = tmp_path / "compose.override.yaml"
    override.write_text(original, encoding="utf-8")
    before = load_override(override)["services"]

    document = load_override(override)
    assert extend_override(document, {}, "shop", candidate(), 8000) is True
    write_extended(override, document)

    after = load_override(override)["services"]
    assert after["worker"] == before["worker"]
    assert "localghost" in after["web"]["networks"]
    assert set(before["web"].get("networks") or ()) <= set(after["web"]["networks"])
    labels = str(after["web"]["labels"])
    assert "loadbalancer.server.port" in labels
    assert "red" in labels
    # The comment stays on the shared block, wherever that is written now.
    assert original.count("#") <= override.read_text(encoding="utf-8").count("#")


@pytest.mark.parametrize(
    "worker",
    [
        "*web",
        "{<<: *web, command: work}",
        "{<<: {<<: *web}, command: work}",
        "{<<: *web, labels: [com.example.team=blue]}",
        "{x-like: *web}",
        "{extends: web, command: work}",
        "{extends: {service: beat}}\n  beat: {extends: {service: web}}",
    ],
)
def test_a_service_that_another_one_takes_over_is_left_alone(
    tmp_path: Path, worker: str
) -> None:
    override = tmp_path / "compose.override.yaml"
    original = f"services:\n  web: &web\n    build: .\n  worker: {worker}\n"
    override.write_text(original, encoding="utf-8")

    with pytest.raises(click.ClickException) as refused:
        extend_override(load_override(override), {}, "shop", candidate(), 8000)
    others = "'worker', 'beat'" if "beat" in worker else "'worker'"
    assert f"the route for 'web' would reach {others} too" in refused.value.message


def test_a_route_that_is_there_already_is_left_as_it_is(tmp_path: Path) -> None:
    override = tmp_path / "compose.override.yaml"
    override.write_text("services:\n  web:\n    build: .\n", encoding="utf-8")
    document = load_override(override)
    extend_override(document, {}, "shop", candidate(), 8000)
    routed = render_override(document)
    worker = "services:\n  worker: {extends: web}\n"
    override.write_text(routed.replace("services:\n", worker), encoding="utf-8")

    again = load_override(override)
    assert extend_override(again, {}, "shop", candidate(), 8000) is False


@pytest.mark.parametrize(
    "worker",
    [
        "{extends: {service: web, file: base.yaml}}",
        "{extends: worker}",
        "{extends: [web]}",
        "{extends: {service: [web]}}",
    ],
)
def test_what_extends_another_service_does_not_matter(
    tmp_path: Path, worker: str
) -> None:
    override = tmp_path / "compose.override.yaml"
    override.write_text(
        f"services:\n  web:\n    build: .\n  worker: {worker}\n", encoding="utf-8"
    )

    document = load_override(override)
    assert extend_override(document, {}, "shop", candidate(), 8000) is True


def test_tags_and_odd_values_of_other_services_are_no_reason_to_refuse(
    tmp_path: Path,
) -> None:
    override = tmp_path / "compose.override.yaml"
    override.write_text(
        "services:\n"
        "  worker:\n"
        "    labels: !override [a=b]\n"
        "    networks: !override [backend]\n"
        "    command: !reset\n"
        "    cpus: .nan\n"
        "  odd: {networks: true}\n",
        encoding="utf-8",
    )

    document = load_override(override)
    assert extend_override(document, {}, "shop", candidate(), 8000) is True
    assert "!override [backend]" in render_override(document)


# The last line of each shows the column for the labels that are added.
INDENTED = {
    "by four": """\
services:
    web:
        environment:
            GREETING: |
                hello
                there

        # published by the hub
        ports:
            - "8000"
    worker:
        command: >
            celery -A shop worker
            --loglevel info

        # keep it small
        mem_limit: 256m
#           - traefik.enable=true
""",
    "by four, most of it below an anchor": """\
x-app: &app
    restart: unless-stopped
    networks:
        - default
services:
    web:
        <<: *app
#           - traefik.enable=true
""",
    "with dashes under the key": """\
services:
  web:
    ports:
    - "8000"
    # one per host
    volumes:
    - type: bind
      source: .
      target: /app
  worker: &worker
    command:
    - celery
    - worker  # just the one
#   - traefik.enable=true
""",
    "with an empty item first": """\
services:
  web:
    command:
      -
      - serve
  worker:
    volumes:
      - type: bind
        source: .
        target: /app
#     - traefik.enable=true
""",
    "with an alias first": """\
x-volumes:
  the source: &source .:/app
services:
  web:
    volumes:
      - *source
      - data:/data
  worker:
    volumes:
      - *source
#     - traefik.enable=true
""",
    "by three, but for one line": """\
services:
   web:
      ports:
         - "8000"
      environment:
        A: this line may move
   worker:
      environment:
         A: b
         # why
         C: d
      labels:
         - a=b
#        - traefik.enable=true
""",
}


@pytest.mark.parametrize("original", INDENTED.values(), ids=INDENTED)
def test_extending_keeps_the_indentation_of_the_file(
    tmp_path: Path, original: str
) -> None:
    override = tmp_path / "compose.override.yaml"
    override.write_text(original, encoding="utf-8")
    before = load_override(override)["services"]

    document = load_override(override)
    assert extend_override(document, {}, "shop", candidate(), 8000) is True
    write_extended(override, document)

    text = override.read_text(encoding="utf-8")
    written = [line.rstrip() for line in text.splitlines()]
    assert original.splitlines()[-1].replace("#", " ") in written
    # Every line is still there, in the same order.
    rest = iter(written)
    kept = [line for line in original.splitlines() if "may move" not in line]
    assert [line for line in kept if line not in rest] == []
    after = load_override(override)["services"]
    assert after.get("worker") == before.get("worker")
    for key, value in before["web"].items():
        assert key == "networks" or after["web"][key] == value


# Each as a diff.
COMMENTED = {
    "in every place": """\
 services:
   # The site.
   web:
     build: .
     labels:
       - com.example.team=red  # who to ask
       # - com.example.role=site
+      - ROUTE
     # Not in production.
     environment:
       DEBUG: "1"
     # ports: ["8000:8000"]
+    networks:
+      default:
+      localghost:

   # Sends the mail.
   worker:
     build: .
 networks:
   backend:  # shared with the other project
+  localghost:
+    external: true

 # Kept between restarts.
 volumes:
   data:
""",
    "a new service, and a text above a comment": """\
 services:
   worker:
     command: |
       work
         # hard
     # and nothing else
+  web:
+    networks:
+      default:
+      localghost:
+    labels:
+      - ROUTE

 # The hub's.
 networks:
   localghost:
     external: true
""",
    "a text at the end": """\
 services:
   web:
     labels:
       com.example.about: >-
         The site.
+      ROUTE
+    networks:
+      default:
+      localghost:

   # Sends the mail.
   worker:
     build: .
 networks: {localghost: {external: true}}
""",
    "lists with a tag, below a start": """\
 # For this machine.
 ---
 # Not committed.
 services:
   web:
     networks: !override
       - default  # but not backend
+      - localghost
     dns: !override ["1.1.1.1"]  # not the router
     ports: !override
       - "8000:80"  # the site
       - "9000:90"  # to debug
+    labels:
+      - ROUTE

   # Sends the mail.
   worker:
     build: .
 networks: {localghost: {external: true}}
""",
    "nothing but comments": """\
 # For this machine.
 # services:
 #   web:
 #     ports: ["8000:80"]
+services:
+  web:
+    networks:
+      default:
+      localghost:
+    labels:
+      - ROUTE
+networks:
+  localghost:
+    external: true
""",
    "a list that is shared, here first": """\
 services:
   web:
     networks: [default, localghost]
-    labels: &common
+    labels:
       - com.example.team=red
+      - ROUTE

   # Sends the mail.
   worker:
-    labels: *common
+    labels: &common
+      - com.example.team=red
 networks: {localghost: {external: true}}
""",
    "a list that is shared, there first": """\
 x-labels: &common
   - com.example.team=red  # who to ask

 # The services.
 services:
   web:
     networks: [default, localghost]
-    labels: *common
+    labels:
+      - com.example.team=red # who to ask
+      - ROUTE

   # Sends the mail.
   worker:
     labels: *common
 networks: {localghost: {external: true}}
""",
    "a merge at the end": """\
 x-log: &log
   logging: {driver: local}
 services:
   web:
     image: shop
 #    build: .
     <<: *log
+    networks:
+      default:
+      localghost:
+    labels:
+      - ROUTE

   # Sends the mail.
   worker:
     image: shop
 networks: {localghost: {external: true}}
""",
    "anchors in what is shared": """\
 x-usual: &usual
   com.example.team: red
 x-app: &app
   labels:
     <<: *usual
     com.example.part: &part shop  # or so
     com.example.also: *part
   networks:
     default: &alone
       # not reachable by its name
       aliases: [&other one, two]
     backend:
       <<: [*alone, {priority: 1}]
       aliases: [*other, three]
     frontend: *alone

 # The services.
 services:
   worker:
     <<: *app
     build: .
   web:
     <<: *app
     build: .
+    labels:
+      <<: *usual
+      com.example.part: *part
+      com.example.also: *part
+      ROUTE
+    networks:
+      default: *alone
+      backend:
+        <<: [*alone, {priority: 1}]
+        aliases: [*other, three]
+      frontend: *alone
+      localghost:
 networks: {localghost: {external: true}}
""",
    "an alias at the end": """\
 x-source: &source .:/app  # to edit it
 # The services.
 services:
   web:
     volumes:
       - data:/data
       - *source
+    networks:
+      default:
+      localghost:
+    labels:
+      - ROUTE

   # Sends the mail.
   worker:
     volumes:
       - *source
 networks: {localghost: {external: true}}
""",
    "a list that ends in an alias": """\
 x-labels:
   - &team com.example.team=red  # who to ask
   # - com.example.role=site
 # The services.
 services:
   web:
     networks: [default, localghost]
     labels:
       - *team
+      - ROUTE
       # - com.example.role=mail

   # Sends the mail.
   worker:
     labels:
       - *team
 networks: {localghost: {external: true}}
""",
    "anchors in what is shared, here first": """\
 services:
   web:
-    networks: &nets
+    networks:
       default:
       backend: &back
         aliases:
           - shop  # as it was called
+      localghost:
-    labels: &common
+    labels:
       - &team com.example.team=red
       - *team
+      - ROUTE

   # Sends the mail.
   worker:
-    networks: *nets
-    labels: *common
+    networks: &nets
+      default:
+      backend: *back
+    labels: &common
+      - *team
+      - *team
 networks: {localghost: {external: true}}
""",
    "on a block that comes into braces": """\
 x-other: {<<: &unused {com.example.team: blue}}
 services:
   web:
-    labels: &labels
+    labels:
       # who to ask
       com.example.team: red  # or blue
       # and that's all
+      ROUTE
+    networks:
+      default:
+      localghost:
-  worker: {labels: {<<: *labels, com.example.role: jobs}}
+  worker: {labels: {<<: &labels {com.example.team: red}, com.example.role: jobs}}
   db: {labels: *labels}
+networks:
+  localghost:
+    external: true
""",
    "on a block that comes into brackets": """\
 services:
   web:
     image: nginx
-    labels: &labels
+    labels:
       # who to ask
       - com.example.team=red  # or blue
+      - ROUTE
+    networks:
+      default:
+      localghost:
-x-labels: [*labels]
+x-labels: [&labels [com.example.team=red]]
+networks:
+  localghost:
+    external: true
""",
}


@pytest.mark.parametrize("expected", COMMENTED.values(), ids=COMMENTED)
def test_a_comment_stays_above_what_it_is_about(tmp_path: Path, expected: str) -> None:
    override = tmp_path / "compose.override.yaml"

    def text(without: str) -> str:
        lines = expected.splitlines(keepends=True)
        return "".join(line[1:] or line for line in lines if line[0] != without)

    override.write_text(text(without="+"), encoding="utf-8")

    document = load_override(override)
    assert extend_override(document, {}, "shop", candidate(), 8000) is True
    # The labels of the route, as one line.
    written = re.sub(
        r"(?m)^( +(?:- )?)traefik.*\n(?: +(?:- )?traefik.*\n)*",
        r"\1ROUTE\n",
        render_override(document),
    )
    assert written == text(without="-")


@pytest.mark.parametrize(
    "original",
    [
        "services:\n  web: {networks: [default], labels: [a=b]}  # ours\n"
        "  # its data\n  db: {image: postgres}\n",
        "services: {web: {networks: {}, labels: {a: b}}, db: {image: postgres}}\n",
        "{services: {web: {networks: [default], labels: []}}, networks: {}}\n",
        "x-labels: &labels\n  # who to ask\n  a: b  # or c\n  # that's all\n"
        "x-base: &base\n  networks: []  # none\n"
        "services:\n  web: {<<: *base, labels: *labels}\n  db: *base\n",
    ],
)
def test_what_is_in_braces_stays_on_its_line(tmp_path: Path, original: str) -> None:
    override = tmp_path / "compose.override.yaml"
    override.write_text(original, encoding="utf-8")

    document = load_override(override)
    assert extend_override(document, {}, "shop", candidate(), 8000) is True
    written, _, _ = render_override(document).partition("networks:\n")
    assert written.count("\n") == original.count("\n")
    assert written.count("#") == original.count("#")


def test_comments_between_a_key_and_its_value_stay_there(tmp_path: Path) -> None:
    override = tmp_path / "compose.override.yaml"
    original = """\
services:
  worker:
    ports: !override
      # instead of the usual
      - "8000:80"
    volumes: &source
      # the source, to edit it
      - .:/app
    environment: !override
      # nothing else
      A: b
    command: |  # in the shell
      work
"""
    override.write_text(original, encoding="utf-8")

    document = load_override(override)
    assert extend_override(document, {}, "shop", candidate(), 8000) is True
    for _ in range(2):
        assert render_override(document).startswith(original)


def test_a_comment_above_a_merge_stays_there(tmp_path: Path) -> None:
    override = tmp_path / "compose.override.yaml"
    original = """\
x-mail: &mail
  # to send it
  <<: {MAIL_HOST: mail}
x-usual: &usual
  environment:
    TZ:
    # to send mail, too

    # (it can do without)
    <<: *mail
    # to find mistakes
    DEBUG: "1"
services:
  worker:
    environment: *mail
    # everything else
    <<: *usual
    command: work
"""
    override.write_text(original, encoding="utf-8")

    document = load_override(override)
    assert extend_override(document, {}, "shop", candidate(), 8000) is True
    for _ in range(2):
        assert render_override(document).startswith(original)


@pytest.mark.parametrize(
    "original",
    [
        "",
        "# no end of line",
        "\n  # a\n---  # b\n\n# c\n",
        "{}\n",
        "---\n",
        "---\n{}\n",
    ],
)
def test_an_override_with_nothing_in_it_is_extended(
    tmp_path: Path, original: str
) -> None:
    override = tmp_path / "compose.override.yaml"
    override.write_text(original, encoding="utf-8")

    document = load_override(override)
    assert extend_override(document, {}, "shop", candidate(), 8000) is True
    written = render_override(document)
    assert written.startswith(original.replace("{}\n", ""))
    assert "\nservices:\n  web:\n" in "\n" + written


# Each with why it is refused, and what to replace by what, as the message says.
WRITTEN_WRONGLY = {
    "a comment that would end up in a text": (
        """\
services:
  web:
    command: |
            serve

      # not a line of it
    environment:
      A: b
""",
        "it would change 'services.web.command'",
        ("      # not", "    # not"),
    ),
    "comments that ruamel can't keep": (
        """\
services:
  worker:
    ports:  # to debug
      - {target: 80, published: 8080}  # the site
      - "9000:9000"
      - "9001:9001"
""",
        "it would no longer be valid YAML",
        ("  # to debug\n", "\n      # to debug\n      # the site\n"),
    ),
}


@pytest.mark.parametrize(
    ("original", "reason", "remedy"), WRITTEN_WRONGLY.values(), ids=WRITTEN_WRONGLY
)
def test_an_override_that_would_be_written_wrongly_is_refused(
    tmp_path: Path, original: str, reason: str, remedy: tuple[str, str]
) -> None:
    override = tmp_path / "compose.override.yaml"
    override.write_text(original, encoding="utf-8")
    with pytest.raises(click.ClickException) as refused:
        extend_override(load_override(override), {}, "shop", candidate(), 8000)
    assert f"cannot be extended safely: {reason}" in refused.value.message
    assert "put comments on lines of their own" in refused.value.message

    remedied = original.replace(*remedy).replace("}  # the site", "}")
    override.write_text(remedied, encoding="utf-8")
    document = load_override(override)
    assert extend_override(document, {}, "shop", candidate(), 8000) is True
