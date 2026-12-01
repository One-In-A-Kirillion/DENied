from alarm import AlarmSystem
from dashboard import start_dashboard


def main() -> None:
    print("wsp gng")

    alarm = AlarmSystem()
    start_dashboard(alarm)

    # ctrl+c breaks out of run(), whose finally block shuts everything down
    try:
        alarm.run()
    except KeyboardInterrupt:
        print("\nshutting down")


if __name__ == "__main__":
    main()