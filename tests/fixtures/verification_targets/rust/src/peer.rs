//! A peer's handshake: match on the state, one arm per event.

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum PeerState {
    Idle,
    Handshaking,
    Connected,
    Failed,
}

pub enum Event {
    Hello,
    Ack,
    Timeout,
}

pub struct Peer {
    state: PeerState,
}

impl Peer {
    pub fn on_event(&mut self, ev: Event) {
        match self.state {
            PeerState::Idle => {
                if let Event::Hello = ev {
                    self.state = PeerState::Handshaking;
                }
            }
            PeerState::Handshaking => match ev {
                Event::Ack => self.state = PeerState::Connected,
                Event::Timeout => self.state = PeerState::Failed,
                Event::Hello => {}
            },
            _ => {}
        }
    }
}
