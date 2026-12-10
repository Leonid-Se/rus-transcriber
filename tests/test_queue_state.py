"""Synthetic queue transitions: no processes and no filesystem access."""
import unittest
from queue_state import apply_event


class QueueStateTests(unittest.TestCase):
    def test_cancel_before_claim_prevents_launch(self):
        state = apply_event(None, {'kind': 'enqueue', 'request': {'script': 'synthetic'}})
        self.assertEqual(state['request'], {'script': 'synthetic'})
        state = apply_event(state, {'kind': 'cancel'})
        self.assertEqual(state['state'], 'cancelled')
        with self.assertRaises(ValueError):
            apply_event(state, {'kind': 'claim', 'token': 'a'})

    def test_cancel_during_claim_prevents_start_and_relaunch(self):
        state = apply_event(None, {'kind': 'enqueue'})
        state = apply_event(state, {'kind': 'claim', 'token': 'a'})
        state = apply_event(state, {'kind': 'cancel'})
        with self.assertRaises(ValueError):
            apply_event(state, {'kind': 'start', 'token': 'a', 'pid': 12, 'started': 34})
        state = apply_event(state, {'kind': 'cancel_ack', 'token': 'a'})
        self.assertEqual(state['state'], 'cancelled')
        with self.assertRaises(ValueError):
            apply_event(state, {'kind': 'claim', 'token': 'b'})

    def test_running_cancellation_is_not_marked_interrupted(self):
        state = apply_event(None, {'kind': 'enqueue'})
        state = apply_event(state, {'kind': 'claim', 'token': 'a'})
        state = apply_event(state, {'kind': 'start', 'token': 'a', 'pid': 12, 'started': 34})
        state = apply_event(state, {'kind': 'cancel'})
        with self.assertRaises(ValueError):
            apply_event(state, {'kind': 'interrupt', 'token': 'a'})

    def test_running_requires_matching_identity_and_final_state_is_final(self):
        state = apply_event(None, {'kind': 'enqueue'})
        state = apply_event(state, {'kind': 'claim', 'token': 'a'})
        with self.assertRaises(ValueError):
            apply_event(state, {'kind': 'start', 'token': 'b', 'pid': 12, 'started': 34})
        state = apply_event(state, {'kind': 'start', 'token': 'a', 'pid': 12, 'started': 34})
        state = apply_event(state, {'kind': 'finish', 'token': 'a', 'result': 'done'})
        with self.assertRaises(ValueError):
            apply_event(state, {'kind': 'cancel'})


if __name__ == '__main__':
    unittest.main()
