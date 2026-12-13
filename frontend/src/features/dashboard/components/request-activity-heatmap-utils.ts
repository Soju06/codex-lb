import type { RequestActivityDay } from "@/features/dashboard/schemas";

const DAY_MS = 24 * 60 * 60 * 1_000;
const REQUEST_ACTIVITY_DAYS = 180;

export type RequestActivityLevel = 0 | 1 | 2 | 3 | 4;

export type RequestActivityCalendarCell = {
  date: string;
  requests: number;
  level: RequestActivityLevel;
};

export type RequestActivityCalendarWeek = Array<RequestActivityCalendarCell | null>;

export type RequestActivityCalendar = {
  weeks: RequestActivityCalendarWeek[];
};

function parseDateOnly(value: string): Date | null {
  const match = /^(\d{4})-(\d{2})-(\d{2})$/.exec(value);
  if (!match) {
    return null;
  }
  const date = new Date(Date.UTC(Number(match[1]), Number(match[2]) - 1, Number(match[3])));
  return date.getUTCFullYear() === Number(match[1]) &&
    date.getUTCMonth() === Number(match[2]) - 1 &&
    date.getUTCDate() === Number(match[3])
    ? date
    : null;
}

function startOfTimeZoneDayAsUtcDate(value: Date, timeZone: string): Date {
  const parts = new Intl.DateTimeFormat("en-US", {
    timeZone,
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
  }).formatToParts(value);
  const values = new Map(parts.map((part) => [part.type, part.value]));
  return new Date(
    Date.UTC(
      Number(values.get("year")),
      Number(values.get("month")) - 1,
      Number(values.get("day")),
    ),
  );
}

function addDays(value: Date, amount: number): Date {
  return new Date(value.getTime() + amount * DAY_MS);
}

function formatDateOnly(value: Date): string {
  return value.toISOString().slice(0, 10);
}

function activityLevel(requests: number, maximumRequests: number): RequestActivityLevel {
  if (requests <= 0 || maximumRequests <= 0) {
    return 0;
  }
  return Math.min(4, Math.max(1, Math.ceil((requests / maximumRequests) * 4))) as RequestActivityLevel;
}

export function getTimeZoneDateKey(value = new Date(), timeZone = "UTC"): string {
  return formatDateOnly(startOfTimeZoneDayAsUtcDate(value, timeZone));
}

function timeZoneOffsetMs(value: Date, timeZone: string): number {
  const parts = new Intl.DateTimeFormat("en-US", {
    timeZone,
    hourCycle: "h23",
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
  }).formatToParts(value);
  const values = new Map(parts.map((part) => [part.type, Number(part.value)]));
  const localAsUtc = Date.UTC(
    values.get("year") ?? 0,
    (values.get("month") ?? 1) - 1,
    values.get("day") ?? 1,
    values.get("hour") ?? 0,
    values.get("minute") ?? 0,
    values.get("second") ?? 0,
    value.getMilliseconds(),
  );
  return localAsUtc - value.getTime();
}

export function msUntilNextTimeZoneDay(value = new Date(), timeZone = "UTC"): number {
  const nextDayNominalMs = addDays(startOfTimeZoneDayAsUtcDate(value, timeZone), 1).getTime();
  const initialGuessMs = nextDayNominalMs - timeZoneOffsetMs(value, timeZone);
  let boundaryMs = nextDayNominalMs - timeZoneOffsetMs(new Date(initialGuessMs), timeZone);
  const nextDateKey = formatDateOnly(new Date(nextDayNominalMs));
  if (getTimeZoneDateKey(new Date(boundaryMs), timeZone) !== nextDateKey) {
    // Some timezones spring forward at 00:00 -> 01:00, so midnight itself does not exist.
    boundaryMs = initialGuessMs;
  }
  return Math.max(1_000, boundaryMs - value.getTime() + 50);
}

export function buildRequestActivityCalendarForDate(
  days: RequestActivityDay[],
  endDateKey: string,
): RequestActivityCalendar {
  const end = parseDateOnly(endDateKey) ?? startOfTimeZoneDayAsUtcDate(new Date(), "UTC");
  const start = addDays(end, -(REQUEST_ACTIVITY_DAYS - 1));
  const startDate = formatDateOnly(start);
  const endDate = formatDateOnly(end);
  const requestsByDate = new Map<string, number>();

  for (const day of days) {
    if (day.date < startDate || day.date > endDate || !parseDateOnly(day.date)) {
      continue;
    }
    requestsByDate.set(day.date, (requestsByDate.get(day.date) ?? 0) + day.requests);
  }

  const maximumRequests = Math.max(0, ...requestsByDate.values());
  const gridStart = addDays(start, -start.getUTCDay());
  const gridEnd = addDays(end, 6 - end.getUTCDay());
  const weeks: RequestActivityCalendarWeek[] = [];

  for (let weekStart = gridStart; weekStart <= gridEnd; weekStart = addDays(weekStart, 7)) {
    const week: RequestActivityCalendarWeek = [];
    for (let offset = 0; offset < 7; offset += 1) {
      const date = addDays(weekStart, offset);
      const dateValue = formatDateOnly(date);
      if (dateValue < startDate || dateValue > endDate) {
        week.push(null);
        continue;
      }
      const requests = requestsByDate.get(dateValue) ?? 0;
      week.push({
        date: dateValue,
        requests,
        level: activityLevel(requests, maximumRequests),
      });
    }
    weeks.push(week);
  }

  return { weeks };
}

export function buildRequestActivityCalendar(
  days: RequestActivityDay[],
  today = new Date(),
  timeZone = "UTC",
): RequestActivityCalendar {
  return buildRequestActivityCalendarForDate(days, getTimeZoneDateKey(today, timeZone));
}
