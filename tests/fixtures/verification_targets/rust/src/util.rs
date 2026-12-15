pub fn clamp(x: i64, lo: i64, hi: i64) -> i64 {
    let y = if x < lo { lo } else { x };
    if y > hi { hi } else { y }
}
