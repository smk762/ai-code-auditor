export interface Message {
  id: number;
  body: string;
}

export function serializeMessage(m: Message): string {
  const body = encodeURIComponent(m.body);
  return `${m.id}:${body}`;
}

export function deserializeMessage(s: string): Message {
  const at = s.indexOf(":");
  const id = Number(s.slice(0, at));
  return { id, body: decodeURIComponent(s.slice(at + 1)) };
}
