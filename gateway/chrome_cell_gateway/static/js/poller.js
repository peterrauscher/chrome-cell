// Runs a task on an interval while the tab is visible. Failures back off exponentially, so an
// unreachable gateway is not hammered, and a hidden tab polls nothing at all.

export class Poller {
  /**
   * @param task async function; a rejection counts as a failure
   * @param onRetry called as onRetry(error, delayMs) after each failure
   */
  constructor(task, { interval = 2000, maxInterval = 15000, onRetry = () => {} } = {}) {
    this.task = task;
    this.interval = interval;
    this.maxInterval = maxInterval;
    this.onRetry = onRetry;
    this.failures = 0;
    this.timer = 0;
    this.running = false;
    this.stopped = true;
    this.onVisibility = () => (document.hidden ? this.clearTimer() : this.now());
  }

  start() {
    this.stopped = false;
    document.addEventListener("visibilitychange", this.onVisibility);
    this.now();
  }

  stop() {
    this.stopped = true;
    this.clearTimer();
    document.removeEventListener("visibilitychange", this.onVisibility);
  }

  /** Runs the task right away (unless it is already running) and restarts the schedule. */
  async now() {
    this.clearTimer();
    if (this.stopped || this.running || document.hidden) return;
    this.running = true;
    let delay = this.interval;
    try {
      await this.task();
      this.failures = 0;
    } catch (error) {
      this.failures += 1;
      delay = Math.min(this.interval * 2 ** (this.failures - 1), this.maxInterval);
      this.onRetry(error, delay);
    } finally {
      this.running = false;
    }
    if (!this.stopped && !document.hidden) this.timer = setTimeout(() => this.now(), delay);
  }

  clearTimer() {
    clearTimeout(this.timer);
    this.timer = 0;
  }
}
