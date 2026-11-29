import unittest
from unittest.mock import patch

from runner import Status
from server import execute, validate


class ExecutionTests(unittest.TestCase):
    @patch("runner.sandbox")
    def test_cpp_compiles_once_and_reuses_artifact(self, sandbox):
        binary = b"\x7fELF\0"
        sandbox.side_effect = [(0, binary, b""), (0, b"5\n", b""), (0, b"-1\n", b"")]
        source = "int main() {}"
        results = execute("cpp", source, ["2 3", "-3 2"])
        self.assertEqual([item.stdout for item in results], ["5\n", "-1\n"])
        self.assertEqual(
            [call.args[2] for call in sandbox.call_args_list],
            [source.encode(), binary + b"2 3", binary + b"-3 2"],
        )

    @patch("runner.sandbox")
    def test_cpp_stops_when_compilation_fails(self, sandbox):
        sandbox.return_value = (42, b"", b"compilation failed")
        results = execute("cpp", "invalid source", ["", ""])
        self.assertEqual(results[0].status, Status.COMPILATION_ERROR)
        sandbox.assert_called_once()

    def test_validation_rejects_an_unknown_runtime_and_empty_inputs(self):
        for request in (
            {"language": "sh", "source": "example", "inputs": [""]},
            {"language": "python", "source": "print(1)", "inputs": []},
        ):
            with self.assertRaises(ValueError):
                validate(request)
