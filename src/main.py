from alarm import AlarmSystem
from dashboard import start_dashboard


def main():
    print("wsp gng")

    alarm = AlarmSystem()
    start_dashboard(alarm)
    alarm.run()


if __name__ == "__main__":
    main()