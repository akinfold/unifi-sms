const uiDates = (() => {
  const twoDigits = value => String(value).padStart(2, '0');

  function dateTime(timestamp) {
    if (!timestamp) return '';
    const date = new Date(timestamp);
    if (Number.isNaN(date.getTime())) return '';
    const day = [twoDigits(date.getDate()), twoDigits(date.getMonth() + 1), String(date.getFullYear()).padStart(4, '0')];
    const time = [date.getHours(), date.getMinutes(), date.getSeconds()].map(twoDigits);
    return day.join('.') + ' ' + time.join(':');
  }

  const calendarDate = iso => iso.split('-').reverse().join('.');

  function parseCalendarDate(text) {
    const match = /^(\d{2})\.(\d{2})\.(\d{4})$/.exec(text.trim());
    if (!match) return '';
    const [, day, month, year] = match;
    const iso = `${year}-${month}-${day}`;
    const date = new Date(`${iso}T00:00:00Z`);
    return !Number.isNaN(date.getTime()) && date.toISOString().slice(0, 10) === iso ? iso : '';
  }

  return {dateTime, calendarDate, parseCalendarDate};
})();

for (const time of document.querySelectorAll('time[data-local-time]')) {
  time.textContent = uiDates.dateTime(time.dateTime) || time.textContent;
}
