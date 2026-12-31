from station.runner import run_cli

def main() -> int:
    from station.prototypes.echo import EchoPrototype

    return run_cli(
        prog_name="station.run_station",
        prototype_class=EchoPrototype,
        prototype_kind="echo",
    )

if __name__ == "__main__":
    raise SystemExit(main())
