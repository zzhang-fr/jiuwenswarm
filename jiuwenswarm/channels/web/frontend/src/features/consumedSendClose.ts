/**
 * The closing status of a chat message a plugin consumed.
 *
 * When a Gateway plugin answers `chat.send` itself, no turn starts, so the Gateway sends the frame's connection a
 * `chat.processing_status` with `is_processing: false`, the frame's `request_id` and `consumed: true`. That event
 * closes that request only. The chat frees the session with it only while the session still waits on that very send:
 * the local send has not been taken over by a turn's `processing_status: true`, and no later send replaced it. A turn
 * that started meanwhile, or a newer send, keeps the session busy, and its own closing status frees it.
 */
export function consumedCloseApplies(
  payload: Record<string, unknown>,
  localSendPending: boolean,
  localSendRequestId: string | undefined,
): boolean {
  if (payload.consumed !== true) return true;
  const requestId = typeof payload.request_id === 'string' ? payload.request_id : '';
  return localSendPending && requestId !== '' && requestId === localSendRequestId;
}
