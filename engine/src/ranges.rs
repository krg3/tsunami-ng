//! Which blocks a receiver has, and which parts of the file are safely written.

use std::collections::BTreeMap;

/// One bit per block, with a count and the lowest block still missing.
pub struct Bitmap {
    words: Vec<u64>,
    len: u64,
    count: u64,
    lowest_missing: u64,
}

impl Bitmap {
    pub fn new(len: u64) -> Bitmap {
        Bitmap { words: vec![0; len.div_ceil(64) as usize], len, count: 0, lowest_missing: 0 }
    }

    pub fn len(&self) -> u64 {
        self.len
    }

    pub fn is_empty(&self) -> bool {
        self.len == 0
    }

    pub fn count(&self) -> u64 {
        self.count
    }

    pub fn complete(&self) -> bool {
        self.count == self.len
    }

    pub fn get(&self, index: u64) -> bool {
        self.words[(index / 64) as usize] & (1 << (index % 64)) != 0
    }

    /// Mark a block received; false if it already was.
    pub fn set(&mut self, index: u64) -> bool {
        let word = &mut self.words[(index / 64) as usize];
        let bit = 1u64 << (index % 64);
        if *word & bit != 0 {
            return false;
        }
        *word |= bit;
        self.count += 1;
        if index == self.lowest_missing {
            self.lowest_missing = self.next_zero(index, self.len);
        }
        true
    }

    /// Mark blocks 0..end received, as for a resumed transfer.
    pub fn set_prefix(&mut self, end: u64) {
        for index in 0..end.min(self.len) {
            self.set(index);
        }
    }

    pub fn lowest_missing(&self) -> u64 {
        self.lowest_missing
    }

    /// The first missing block in from..to, or to.
    fn next_zero(&self, from: u64, to: u64) -> u64 {
        let mut index = from;
        while index < to {
            let word = self.words[(index / 64) as usize] | ((1u64 << (index % 64)) - 1);
            if word != u64::MAX {
                return (index - index % 64 + (!word).trailing_zeros() as u64).min(to);
            }
            index = index - index % 64 + 64;
        }
        to
    }

    /// The first received block in from..to, or to.
    fn next_one(&self, from: u64, to: u64) -> u64 {
        let mut index = from;
        while index < to {
            let word = self.words[(index / 64) as usize] & !((1u64 << (index % 64)) - 1);
            if word != 0 {
                return (index - index % 64 + word.trailing_zeros() as u64).min(to);
            }
            index = index - index % 64 + 64;
        }
        to
    }

    /// Append the missing ranges in from..to to out, as (start, count), stopping once out
    /// holds max ranges. Returns where it stopped (to if it got there) and how many
    /// blocks it listed.
    pub fn missing(&self, from: u64, to: u64, max: usize, out: &mut Vec<(u64, u32)>) -> (u64, u64) {
        let to = to.min(self.len);
        let mut index = from.max(self.lowest_missing).min(to);
        let mut listed = 0;
        while index < to {
            if out.len() >= max {
                return (index, listed);
            }
            let start = self.next_zero(index, to);
            if start >= to {
                break;
            }
            let end = self.next_one(start, to).min(start + u32::MAX as u64);
            out.push((start, (end - start) as u32));
            listed += end - start;
            index = end;
        }
        (to, listed)
    }
}

/// Blocks waiting to be sent again, as separate ranges, lowest first. The receiver asks
/// again for what has not come yet, which may still be waiting here: each block waits once.
#[derive(Default)]
pub struct Pending {
    ranges: BTreeMap<u64, u64>,
}

impl Pending {
    pub fn len(&self) -> usize {
        self.ranges.len()
    }

    pub fn is_empty(&self) -> bool {
        self.ranges.is_empty()
    }

    /// Add blocks start..end.
    pub fn insert(&mut self, mut start: u64, mut end: u64) {
        if start >= end {
            return;
        }
        if let Some((&before, &before_end)) = self.ranges.range(..=start).next_back() {
            if before_end >= end {
                return;
            }
            if before_end >= start {
                start = before;
            }
        }
        while let Some((&next, &next_end)) = self.ranges.range(start..=end).next() {
            self.ranges.remove(&next);
            end = end.max(next_end);
        }
        self.ranges.insert(start, end);
    }

    /// Take the lowest block.
    pub fn pop(&mut self) -> Option<u64> {
        let (block, end) = self.ranges.pop_first()?;
        if block + 1 < end {
            self.ranges.insert(block + 1, end);
        }
        Some(block)
    }
}

/// The byte ranges written to a file, kept as the length of the gapless start plus the
/// separate ranges beyond it.
pub struct Written {
    gapless: u64,
    beyond: BTreeMap<u64, u64>,
}

impl Written {
    pub fn new(gapless: u64) -> Written {
        Written { gapless, beyond: BTreeMap::new() }
    }

    pub fn gapless(&self) -> u64 {
        self.gapless
    }

    pub fn insert(&mut self, mut start: u64, mut end: u64) {
        if start <= self.gapless {
            self.gapless = self.gapless.max(end);
            while let Some((&next, &next_end)) = self.beyond.iter().next() {
                if next > self.gapless {
                    break;
                }
                self.beyond.remove(&next);
                self.gapless = self.gapless.max(next_end);
            }
            return;
        }
        // Merge with the range just before and the ones just after.
        if let Some((&before, &before_end)) = self.beyond.range(..=start).next_back() {
            if before_end >= start {
                self.beyond.remove(&before);
                start = before;
                end = end.max(before_end);
            }
        }
        while let Some((&after, &after_end)) = self.beyond.range(start..).next() {
            if after > end {
                break;
            }
            self.beyond.remove(&after);
            end = end.max(after_end);
        }
        self.beyond.insert(start, end);
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn pending_blocks_wait_once() {
        let mut pending = Pending::default();
        for (start, end) in [(10, 12), (5, 7), (11, 14), (5, 7), (6, 6), (14, 15), (4, 6), (20, 21), (0, 1), (3, 16)] {
            pending.insert(start, end);
        }
        assert_eq!(pending.len(), 3);
        let blocks: Vec<u64> = std::iter::from_fn(|| pending.pop()).collect();
        assert_eq!(blocks, [vec![0], (3..16).collect(), vec![20]].concat());
        assert!(pending.is_empty());
    }

    #[test]
    fn bitmap_tracks_missing() {
        let mut map = Bitmap::new(200);
        for i in (0..200).filter(|i| ![3, 4, 70, 199].contains(i)) {
            assert!(map.set(i));
        }
        assert!(!map.set(5));
        assert_eq!(map.count(), 196);
        assert_eq!(map.lowest_missing(), 3);
        let mut out = Vec::new();
        assert_eq!(map.missing(0, 200, 10, &mut out), (200, 4));
        assert_eq!(out, vec![(3, 2), (70, 1), (199, 1)]);
        out.clear();
        assert_eq!(map.missing(0, 200, 1, &mut out), (5, 2));
        out.clear();
        assert_eq!(map.missing(5, 100, 10, &mut out), (100, 1));
        assert_eq!(out, vec![(70, 1)]);
        for i in [3, 4, 70, 199] {
            map.set(i);
        }
        assert!(map.complete());
        assert_eq!(map.lowest_missing(), 200);
    }

    #[test]
    fn bitmap_large_gap() {
        let mut map = Bitmap::new(1000);
        map.set(999);
        let mut out = Vec::new();
        map.missing(0, 1000, 10, &mut out);
        assert_eq!(out, vec![(0, 999)]);
        map.set_prefix(500);
        assert_eq!(map.lowest_missing(), 500);
    }

    #[test]
    fn written_merges() {
        let mut written = Written::new(100);
        written.insert(300, 400);
        written.insert(200, 250);
        written.insert(250, 300);
        assert_eq!(written.gapless(), 100);
        written.insert(100, 200);
        assert_eq!(written.gapless(), 400);
        written.insert(500, 600);
        written.insert(450, 550);
        written.insert(400, 450);
        assert_eq!(written.gapless(), 600);
    }
}
