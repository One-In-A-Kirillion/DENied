import signal

from alarm import AlarmSystem
from dashboard import start_dashboard


# `kill` / systemd stop (SIGTERM) should shut down the same way ctrl+c does
def _terminate(*_: object) -> None:
    raise KeyboardInterrupt


def main() -> None:
    print("wsp gng")
    signal.signal(signal.SIGTERM, _terminate)

    # ctrl+c breaks out of run(). the finally covers the dashboard failing to start too
    try:
        alarm = AlarmSystem() # cleans up after itself if it fails
        try:
            start_dashboard(alarm)
            alarm.run()
        finally:
            alarm.shutdown()
    except KeyboardInterrupt:
        print("\nshutting down")


if __name__ == "__main__":
    main()
