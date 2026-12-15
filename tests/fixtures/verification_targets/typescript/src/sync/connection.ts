// A connection's lifecycle, driven by events.
export enum ConnState {
  Idle = "idle",
  Connecting = "connecting",
  Open = "open",
  Closed = "closed",
}

export type ConnEvent = { type: "dial" } | { type: "opened" } | { type: "dropped" } | { type: "close" };

export class Connection {
  private state: ConnState = ConnState.Idle;

  handle(event: ConnEvent): void {
    switch (this.state) {
      case ConnState.Idle:
        if (event.type === "dial") this.state = ConnState.Connecting;
        break;
      case ConnState.Connecting:
        if (event.type === "opened") this.state = ConnState.Open;
        break;
      case ConnState.Open:
        if (event.type === "dropped") this.state = ConnState.Connecting;
        if (event.type === "close") this.state = ConnState.Closed;
        break;
      default:
        break;
    }
  }
}
