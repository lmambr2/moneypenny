// Copyright (c) 2026 Lane Ambrose
// SPDX-License-Identifier: MIT

//! Recover a [`std::sync::Mutex`] after the thread that held it panicked.
//!
//! Poison means that holder panicked. Panicking again in the media appliance
//! would take the voice path down with it, so callers keep the inner value.

use std::sync::{Mutex, MutexGuard};

pub fn mutex<T>(mutex: &Mutex<T>) -> MutexGuard<'_, T> {
    mutex
        .lock()
        .unwrap_or_else(|poisoned| poisoned.into_inner())
}

pub trait PoisonTolerant<T> {
    fn lock_or_recover(&self) -> MutexGuard<'_, T>;
}

impl<T> PoisonTolerant<T> for Mutex<T> {
    fn lock_or_recover(&self) -> MutexGuard<'_, T> {
        mutex(self)
    }
}

#[cfg(test)]
mod tests {
    use std::sync::{Arc, Mutex};
    use std::thread;

    use super::mutex;

    #[test]
    fn recovers_the_value_after_another_thread_poisons_the_mutex() {
        let shared = Arc::new(Mutex::new(7_i32));
        let worker = Arc::clone(&shared);
        let _ = thread::spawn(move || {
            let _guard = worker.lock().expect("lock");
            panic!("poison the mutex");
        })
        .join();

        assert!(shared.lock().is_err());
        assert_eq!(*mutex(&shared), 7);
    }
}
