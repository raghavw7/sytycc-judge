"""Measure per-case overhead using a fixed, trusted Python fixture."""

import argparse
import statistics
import subprocess
import sys
import time

from runner import run

SOURCE = "a,b=map(int,input().split()); print(a+b)"


def docker_case(stdin):
    result = run("python", SOURCE, stdin)
    if result.status != "completed":
        raise RuntimeError(result.status)
    return result.stdout


def isolate_case(stdin, box_id):
    base = ["isolate", f"--box-id={box_id}", "--cg", "--silent"]
    subprocess.run([*base, "--init"], stdout=subprocess.DEVNULL, check=True, timeout=10)
    try:
        completed = subprocess.run(
            [*base, "--processes=1", "--cg-mem=131072", "--time=2",
             "--wall-time=5", "--run", "--", "/usr/bin/python3", "-I", "-B", "-c", SOURCE],
            input=stdin, text=True, capture_output=True, check=True, timeout=10,
        )
        return completed.stdout
    finally:
        subprocess.run([*base, "--cleanup"], check=True, timeout=10)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("engine", choices=("docker", "isolate"))
    parser.add_argument("--cases", type=int, default=100)
    parser.add_argument("--box-id", type=int, help="An exclusive Isolate box reserved for this benchmark")
    args = parser.parse_args()
    if args.cases < 1:
        parser.error("--cases must be positive")
    if not sys.platform.startswith("linux"):
        parser.error("run this benchmark on Linux")
    if args.engine == "isolate" and (args.box_id is None or args.box_id < 0):
        parser.error("Isolate requires an exclusive nonnegative --box-id")

    timings = []
    for index in range(args.cases):
        started = time.perf_counter()
        stdin = f"{index} 1\n"
        output = docker_case(stdin) if args.engine == "docker" else isolate_case(stdin, args.box_id)
        timings.append(time.perf_counter() - started)
        if output.strip() != str(index + 1):
            raise RuntimeError(f"Incorrect fixture result on case {index + 1}")
    p95 = sorted(timings)[(95 * len(timings) + 99) // 100 - 1]
    print(f"{args.engine}: {len(timings)} cases in {sum(timings):.3f}s, "
          f"median {statistics.median(timings) * 1000:.1f}ms, p95 {p95 * 1000:.1f}ms")


if __name__ == "__main__":
    main()
