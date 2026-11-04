"""Verify the public trajectory-buffer and PPO data contracts."""

# MIT License
#
# Copyright (c) 2026 Andreas Merkle (web@blue-andi.de)
#
# Permission is hereby granted, free of charge, to any person obtaining a copy
# of this software and associated documentation files (the "Software"), to deal
# in the Software without restriction, including without limitation the rights
# to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
# copies of the Software, and to permit persons to whom the Software is
# furnished to do so, subject to the following conditions:
#
# The above copyright notice and this permission notice shall be included in all
# copies or substantial portions of the Software.
#
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
# IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
# FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
# AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
# LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
# OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
# SOFTWARE.

################################################################################
# Imports
################################################################################

import unittest

import numpy as np
import tensorflow as tf

from trajectory_buffer import (
    Memory,
    TrainingBatch,
    Transition,
)

################################################################################
# Variables
################################################################################

################################################################################
# Classes
################################################################################


class MemoryTests(unittest.TestCase):
    """Exercise the observable behavior of ``Memory``."""

    def test_readiness_counts_all_streams_and_clear_resets_memory(self):
        """Readiness counts streams globally and clearing resets the rollout."""

        memory = Memory(
            training_transition_threshold=3,
            gamma=0.99,
            gae_lambda=0.95,
        )

        memory.store_transition(
            0,
            make_transition(0, episode=1, step=0),
        )
        self.assertFalse(memory.is_ready_for_training())

        memory.store_transition(
            1,
            make_transition(1, episode=1, step=0),
        )
        self.assertFalse(memory.is_ready_for_training())

        memory.store_transition(
            0,
            make_transition(2, episode=1, step=1, done=True),
        )
        self.assertTrue(memory.is_ready_for_training())

        memory.clear_memory()
        self.assertFalse(memory.is_ready_for_training())

        # Clearing also releases the previously inferred observation shape.
        memory.store_transition(
            2,
            make_transition(
                3,
                episode=1,
                step=0,
                observation_shape=(3,),
            ),
        )
        self.assertFalse(memory.is_ready_for_training())

    def test_storage_rejects_incompatible_shape_and_non_contiguous_steps(self):
        """Storage rejects shape, step, and episode-order violations."""

        memory = Memory(
            training_transition_threshold=3,
            gamma=0.99,
            gae_lambda=0.95,
        )

        with self.assertRaisesRegex(ValueError, "first transition"):
            memory.store_transition(
                0,
                make_transition(0, episode=1, step=1),
            )

        memory.store_transition(
            0,
            make_transition(0, episode=1, step=0),
        )

        with self.assertRaisesRegex(ValueError, "observation shape"):
            memory.store_transition(
                0,
                make_transition(
                    1,
                    episode=1,
                    step=1,
                    observation_shape=(3,),
                ),
            )

        with self.assertRaisesRegex(ValueError, "stream 0"):
            memory.store_transition(
                0,
                make_transition(2, episode=1, step=2),
            )

        # Rejected transitions did not mutate the stream.
        memory.store_transition(
            0,
            make_transition(1, episode=1, step=1, done=True),
        )

        with self.assertRaisesRegex(ValueError, "episode 2"):
            memory.store_transition(
                0,
                make_transition(2, episode=3, step=0),
            )

        # Episode identifiers advance by one and resets start at step zero.
        memory.store_transition(
            0,
            make_transition(2, episode=2, step=0),
        )

    def test_episode_statistics_include_only_completed_episodes(self):
        """Statistics include completed episodes but exclude open rollouts."""

        memory = Memory(
            training_transition_threshold=99,
            gamma=0.99,
            gae_lambda=0.95,
        )

        memory.store_transition(
            0,
            make_transition(
                0,
                episode=1,
                step=0,
                reward=1.0,
            ),
        )
        self.assertIsNone(memory.get_episode_statistics())

        memory.store_transition(
            0,
            make_transition(
                1,
                episode=1,
                step=1,
                reward=3.0,
                done=True,
            ),
        )
        memory.store_transition(
            0,
            make_transition(
                2,
                episode=2,
                step=0,
                reward=100.0,
            ),
        )
        memory.store_transition(
            1,
            make_transition(
                3,
                episode=1,
                step=0,
                reward=2.0,
                done=True,
            ),
        )

        statistics = memory.get_episode_statistics()

        self.assertIsNotNone(statistics)
        self.assertAlmostEqual(statistics.mean_episode_reward, 3.0)
        self.assertAlmostEqual(statistics.mean_episode_steps, 1.5)
        self.assertEqual(statistics.completed_episode_count, 2)

    def test_dataset_computes_bootstrapped_gae_across_boundaries(self):
        """GAE respects terminal boundaries and independent stream bootstraps."""

        memory = Memory(
            training_transition_threshold=1,
            gamma=1.0,
            gae_lambda=1.0,
        )

        # Stream 0 contains one terminal episode and one open rollout tail.
        memory.store_transition(
            0,
            make_transition(
                0,
                episode=1,
                step=0,
                reward=1.0,
                value=0.0,
                observation_shape=(1,),
            ),
        )
        memory.store_transition(
            0,
            make_transition(
                1,
                episode=1,
                step=1,
                reward=2.0,
                value=0.0,
                done=True,
                observation_shape=(1,),
            ),
        )
        memory.store_transition(
            0,
            make_transition(
                2,
                episode=2,
                step=0,
                reward=4.0,
                value=1.0,
                observation_shape=(1,),
            ),
        )

        # Stream 1 is independently bootstrapped.
        memory.store_transition(
            1,
            make_transition(
                3,
                episode=1,
                step=0,
                reward=1.0,
                value=0.5,
                observation_shape=(1,),
            ),
        )

        # All four transitions fit in one batch; each open stream needs its
        # own bootstrap value to calculate the returns.
        dataset = memory.create_training_dataset(
            batch_size=4,
            bootstrap_values={0: 2.0, 1: 1.5},
        )
        batch = next(iter(dataset))

        # Shuffling changes row order, so the fixture ID in each observation
        # lets the test match every tensor value to its source transition.
        actual_by_identifier = {
            int(observation[0]): (
                float(action),
                float(old_log_probability),
                float(return_),
                float(advantage),
            )
            for observation, action, old_log_probability, return_, advantage
            in zip(
                batch.observations.numpy(),
                batch.actions.numpy(),
                batch.old_log_probabilities.numpy(),
                batch.returns.numpy(),
                batch.normalized_advantages.numpy(),
            )
        }

        # The terminal episode returns are 1 + 2 and 2; open tails add their
        # stream-specific bootstraps: 4 + 2 and 1 + 1.5.
        expected_returns = {
            0: 3.0,
            1: 2.0,
            2: 6.0,
            3: 2.5,
        }
        # With gamma=lambda=1, GAE equals return minus the stored value here.
        # Normalize independently to check Memory's advantage normalization.
        raw_advantages = np.asarray([3.0, 2.0, 5.0, 2.0])
        normalized_advantages = (
            raw_advantages - np.mean(raw_advantages)
        ) / (np.std(raw_advantages) + 1e-8)

        # Match by ID, not batch position, because dataset shuffling changes
        # row order; five decimal places allow small float32 rounding errors.
        for identifier, expected_return in expected_returns.items():
            (
                actual_action,
                actual_old_log_probability,
                actual_return,
                actual_advantage,
            ) = actual_by_identifier[identifier]
            # These fixture fields must remain paired with the same observation.
            self.assertAlmostEqual(actual_action, float(identifier), places=5)
            self.assertAlmostEqual(
                actual_old_log_probability,
                -0.1 * identifier,
                places=5,
            )
            # Return checks GAE/bootstrapping; advantage also checks value
            # subtraction and normalization across the rollout.
            self.assertAlmostEqual(actual_return, expected_return, places=5)
            self.assertAlmostEqual(
                actual_advantage,
                normalized_advantages[identifier],
                places=5,
            )

    def test_dataset_contract_keeps_partial_batch_and_requires_bootstrap(self):
        """Dataset creation enforces preconditions and preserves partial batches."""

        empty_memory = Memory(
            training_transition_threshold=1,
            gamma=0.99,
            gae_lambda=0.95,
        )
        # Empty memory has no transitions to slice into a dataset.
        with self.assertRaisesRegex(ValueError, "empty"):
            empty_memory.create_training_dataset(
                batch_size=1,
                bootstrap_values={},
            )

        memory = Memory(
            training_transition_threshold=99,
            gamma=0.99,
            gae_lambda=0.95,
        )
        # Keep the rollout open so its final state requires a bootstrap value.
        for step in range(3):
            memory.store_transition(
                0,
                make_transition(
                    step,
                    episode=1,
                    step=step,
                    reward=1.0,
                ),
            )

        # Check invalid batch size and missing per-stream bootstrap separately.
        with self.assertRaisesRegex(ValueError, "batch_size"):
            memory.create_training_dataset(
                batch_size=0,
                bootstrap_values={0: 0.0},
            )
        with self.assertRaisesRegex(ValueError, "stream 0"):
            memory.create_training_dataset(
                batch_size=2,
                bootstrap_values={},
            )

        # Stream 0 gets its bootstrap; the unused ID adds no stored samples.
        dataset = memory.create_training_dataset(
            batch_size=2,
            bootstrap_values={0: 0.0, 99: 123.0},
        )
        batches = list(dataset)

        # Keep all 3 samples: one full batch and one smaller remainder batch.
        self.assertEqual(
            sorted(int(batch.observations.shape[0]) for batch in batches),
            [1, 2],
        )
        self.assertEqual(
            sum(int(batch.observations.shape[0]) for batch in batches),
            3,
        )

        # Observations have 2 features; each target field has one scalar per sample.
        for batch in batches:
            self.assertIsInstance(batch, TrainingBatch)
            self.assertEqual(batch.observations.dtype, tf.float32)
            self.assertEqual(tuple(batch.observations.shape[1:]), (2,))

            for tensor in (
                batch.actions,
                batch.old_log_probabilities,
                batch.returns,
                batch.normalized_advantages,
            ):
                self.assertEqual(tensor.dtype, tf.float32)
                self.assertEqual(tensor.shape.rank, 1)

################################################################################
# Functions
################################################################################

# pylint: disable=too-many-arguments
def make_transition(
    identifier: int,
    *,
    episode: int,
    step: int,
    reward: float = 0.0,
    value: float = 0.0,
    done: bool = False,
    observation_shape: tuple[int, ...] = (2,),
) -> Transition:
    """Build a deterministic transition fixture for one test scenario."""

    return Transition(
        observation=np.full(
            observation_shape,
            float(identifier),
            dtype=np.float32,
        ),
        action=float(identifier),
        adjusted_log_probability=-0.1 * identifier,
        value=value,
        reward=reward,
        done=done,
        episode=episode,
        step=step,
    )

################################################################################
# Main
################################################################################


if __name__ == "__main__":
    unittest.main()
