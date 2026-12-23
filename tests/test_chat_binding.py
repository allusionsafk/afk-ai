import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from localai.chat_binding import _BRIDGE, PINNED_WEBUI, ChatBinding, inspect_binding
from localai.ops import CommandResult

CID = "a" * 64
EPOCH = "1c8933e4-4296-4500-8024-844c03a746de:123"


def reply(value):
    return CommandResult((), 0, value, "")


def observed(
    compose,
    *,
    container=CID,
    project="afk-localai",
    image=PINNED_WEBUI,
    service="open-webui",
    running=True,
    restarting=False,
    epoch=EPOCH,
):
    return [
        reply(
            "\n".join(
                map(
                    json.dumps,
                    [
                        container,
                        running,
                        restarting,
                        image,
                        {
                            "com.docker.compose.project": project,
                            "com.docker.compose.service": service,
                            "com.docker.compose.project.config_files": str(
                                compose.resolve()
                            ),
                        },
                    ],
                )
            )
        ),
        reply(epoch),
    ]


class ChatBindingTests(TestCase):
    def setUp(self):
        scratch = self.enterContext(TemporaryDirectory())
        # Resolved, as owned_compose_file() returns it: TEMP can be a short 8.3 path.
        self.compose = Path(scratch).resolve() / "docker-compose.yml"
        self.compose.touch()

    def test_invalid_identity_is_never_qualified(self):
        for change in (
            {"container": "b" * 64},
            {"project": "another-project"},
            {"image": "latest"},
            {"service": "other"},
            {"running": False},
            {"restarting": True},
            {"epoch": "not-an-epoch"},
        ):
            with self.subTest(change=change):
                results = iter(observed(self.compose, **change))
                self.assertIsNone(
                    inspect_binding(
                        self.compose,
                        CID,
                        runner=lambda *a, rows=results, **k: next(rows),
                    )
                )

    def test_identity_is_bound_to_full_id_and_observed_generation(self):
        calls = []
        results = iter(observed(self.compose))

        def runner(args, **kwargs):
            calls.append(args)
            return next(results)

        self.assertEqual(
            inspect_binding(self.compose, CID, runner=runner), ChatBinding(CID, EPOCH)
        )
        self.assertEqual(calls[0][-1], CID)
        self.assertIn("exec", calls[1])
        self.assertIn(CID, calls[1])

    def test_wrong_configuration_never_starts_exec(self):
        results = iter(observed(self.compose.parent / "other" / self.compose.name)[:1])
        self.assertIsNone(
            inspect_binding(self.compose, CID, runner=lambda *a, **k: next(results))
        )

    def test_container_helper_compiles_and_uses_the_shipped_image(self):
        compile(_BRIDGE, "<bound Open WebUI helper>", "exec")
        checkout = Path(__file__).resolve().parents[1]
        self.assertIn(
            PINNED_WEBUI, (checkout / "docker-compose.yml").read_text(encoding="utf-8")
        )
