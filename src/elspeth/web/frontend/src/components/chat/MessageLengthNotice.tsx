// src/components/chat/MessageLengthNotice.tsx
import { isMessageTooLong, MESSAGE_TOO_LONG, messageLengthCount } from "@/lib/messageLength";

/**
 * The count of a message near the length limit and, above it, what to do
 * (`advice`).
 * Only the sentence is announced: it appears once, while the count changes
 * with every key.
 */
export function MessageLengthNotice({ text, id, advice = MESSAGE_TOO_LONG }: { text: string; id?: string; advice?: string }) {
  const count = messageLengthCount(text);
  if (count === null) return null;
  const tooLong = isMessageTooLong(text);
  return (
    <div id={id} className={tooLong ? "chat-message-length chat-message-length--over" : "chat-message-length"}>
      <span>{count}</span>
      {tooLong && <span role="alert"> {advice}</span>}
    </div>
  );
}
