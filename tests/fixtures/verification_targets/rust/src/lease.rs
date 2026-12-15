use std::collections::HashMap;

pub struct LeaseTable {
    leases: HashMap<String, (u64, u64)>,
    next_fencing: u64,
}

impl LeaseTable {
    pub fn acquire(&mut self, key: &str, now: u64, ttl: u64) -> Option<u64> {
        if let Some((_, until)) = self.leases.get(key) {
            if *until > now {
                return None;
            }
        }
        self.next_fencing += 1;
        self.leases.insert(key.to_string(), (self.next_fencing, now + ttl));
        Some(self.next_fencing)
    }
}
