// Token state lives in the QuickJS guest. Stream methods inspect it before host I/O.
export function createWebhookCancellation() {
  const clock = Date.now.bind(Date);
  const states = new WeakMap();
  const durations = new WeakMap();
  const none = Object.freeze({canceled: false, due: Infinity, linked: [], listeners: []});
  const alreadyCanceled = Object.freeze({canceled: true, due: Infinity, linked: [], listeners: []});
  const get = token => states.get(token);
  const isToken = token => states.has(token);

  function namedError(name, message) {
    const error = Error(message);
    error.name = name;
    return error;
  }

  function cancel(state, stopOnError = false) {
    if (state.canceled) return;
    state.canceled = true;
    state.due = Infinity;
    const listeners = state.listeners.splice(0).reverse();
    const errors = [];
    for (const listener of listeners) {
      if (!listener.active) continue;
      listener.active = false;
      try { listener.action(); }
      catch (error) {
        if (stopOnError) throw error;
        errors.push(error);
      }
    }
    if (errors.length) {
      const failure = namedError("AggregateException", "One or more cancellation callbacks failed.");
      failure.InnerExceptions = errors;
      throw failure;
    }
  }

  function requested(state, seen = new Set()) {
    if (state.canceled) return true;
    if (seen.has(state) || state.disposed) return false;
    seen.add(state);
    if (clock() >= state.due || state.linked.some(token => requested(get(token), seen))) cancel(state);
    return state.canceled;
  }

  class CancellationToken {
    constructor(canceled = false) {
      if (typeof canceled !== "boolean") throw TypeError("Expected a boolean for CancellationToken");
      states.set(this, canceled ? alreadyCanceled : none);
    }
    get CanBeCanceled() { return get(this) !== none; }
    get IsCancellationRequested() { return requested(get(this)); }
    Equals(other) { return get(this) === get(other); }
    ThrowIfCancellationRequested() {
      if (this.IsCancellationRequested) {
        throw namedError("OperationCanceledException", "The operation was canceled.");
      }
    }
    Register(callback, value) {
      if (typeof callback !== "function") throw TypeError("Expected a cancellation callback");
      const action = arguments.length >= 2 ? () => callback(value) : () => callback();
      const state = get(this);
      const listener = {active: false, action};
      if (requested(state)) action();
      else if (state !== none && !state.disposed) {
        listener.active = true;
        state.listeners.push(listener);
      }
      function unregister() {
        if (!listener.active) return false;
        listener.active = false;
        const index = state.listeners.indexOf(listener);
        if (index !== -1) state.listeners.splice(index, 1);
        return true;
      }
      return Object.freeze({Token: this, Unregister: unregister, Dispose: () => { unregister(); return null; }});
    }
  }

  class TimeSpan {
    constructor(ticks = 0) {
      if (!Number.isSafeInteger(ticks)) throw RangeError("Invalid TimeSpan ticks");
      durations.set(this, ticks);
    }
    get TotalMilliseconds() { return this.Ticks / 10000; }
    get TotalSeconds() { return this.Ticks / 10000000; }
    get Ticks() { return durations.get(this); }
    static FromMilliseconds(value) { return new TimeSpan(Math.trunc(value * 10000)); }
    static FromSeconds(value) { return TimeSpan.FromMilliseconds(value * 1000); }
    static get Zero() { return new TimeSpan(0); }
  }

  Object.defineProperty(CancellationToken, "None", {value: Object.freeze(new CancellationToken())});

  class CancellationTokenSource {
    #state = {canceled: false, disposed: false, due: Infinity, linked: [], listeners: []};
    #token = new CancellationToken();
    #registrations = [];

    constructor(delay) {
      states.set(this.#token, this.#state);
      Object.freeze(this.#token);
      if (delay !== undefined) this.CancelAfter(delay);
    }
    #checkOpen() {
      if (this.#state.disposed) throw namedError("ObjectDisposedException", "The CancellationTokenSource has been disposed.");
    }
    get Token() {
      this.#checkOpen();
      return this.#token;
    }
    get IsCancellationRequested() { return requested(this.#state); }
    Cancel(throwOnFirstException = false) {
      this.#checkOpen();
      cancel(this.#state, throwOnFirstException);
      return null;
    }
    CancelAfter(delay) {
      this.#checkOpen();
      const ms = durations.has(delay) ? Math.trunc(delay.TotalMilliseconds) : delay;
      if (!Number.isInteger(ms) || ms < -1 || ms > 4294967294) throw RangeError("Invalid cancellation delay");
      if (!requested(this.#state)) this.#state.due = ms === -1 ? Infinity : clock()+ms;
      return null;
    }
    TryReset() {
      this.#checkOpen();
      if (requested(this.#state)) return false;
      this.#clear();
      return true;
    }
    #clear() {
      this.#state.due = Infinity;
      for (const listener of this.#state.listeners) listener.active = false;
      this.#state.listeners.length = 0;
    }
    Dispose() {
      if (!this.#state.disposed) {
        requested(this.#state);
        this.#clear();
        for (const registration of this.#registrations) registration.Dispose();
        this.#registrations.length = 0;
        this.#state.linked.length = 0;
        this.#state.disposed = true;
      }
      return null;
    }
    static CreateLinkedTokenSource(...tokens) {
      if (tokens.length === 1 && Array.isArray(tokens[0])) tokens = tokens[0];
      if (!tokens.length || !tokens.every(isToken)) throw TypeError("Expected cancellation tokens");
      const source = new CancellationTokenSource();
      source.#state.linked = tokens.slice();
      source.#registrations = tokens.map(token => token.Register(() => cancel(source.#state)));
      requested(source.#state);
      return source;
    }
  }

  function check(token) {
    if (token === undefined) return;
    if (!isToken(token)) throw TypeError("Expected a CancellationToken");
    if (requested(get(token))) throw namedError("TaskCanceledException", "A task was canceled.");
  }

  const TaskStatus = Object.freeze(Object.assign(function () { throw TypeError("Expected an enum value"); }, {
    Created: 0, WaitingForActivation: 1, WaitingToRun: 2, Running: 3,
    WaitingForChildrenToComplete: 4, RanToCompletion: 5, Canceled: 6, Faulted: 7
  }));
  return {check, isToken, TimeSpan, namespace: Object.freeze({CancellationToken, CancellationTokenSource,
    Tasks: Object.freeze({TaskStatus})})};
}
