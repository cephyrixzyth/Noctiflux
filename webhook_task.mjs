// The guest waits on host calls, so compatibility tasks have already completed.
export function completedTask(action) {
  let value, failure, failed = false;
  try { value = action(); }
  catch (error) { failed = true; failure = error; }
  const canceled = failed && failure?.name === "TaskCanceledException";
  const faulted = failed && !canceled;
  function aggregate() {
    const message = "One or more errors occurred. (" + (failure?.message ?? String(failure)) + ")";
    return Object.assign(Error(message), {name: "AggregateException", Message: message,
      InnerException: failure, InnerExceptions: [failure]});
  }
  const result = () => {
    if (failed) throw failure;
    return value;
  };
  return {
    get Result() { return result(); },
    IsCompleted: true,
    IsCompletedSuccessfully: !failed,
    IsCanceled: canceled,
    IsFaulted: faulted,
    Status: canceled ? 6 : faulted ? 7 : 5,
    get Exception() { return faulted ? aggregate() : null; },
    GetAwaiter: () => ({IsCompleted: true, GetResult: result}),
    Wait: () => { if (failed) throw aggregate(); },
    AsTask() { return this; }
  };
}
