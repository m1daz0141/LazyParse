"""Logical quest measurements over an uninterrupted, published damage stream.

Rules have limited live validation on JP Classic. Raw segment totals remain the
authority; inferred boundaries never delete records or issue capture commands.
"""
from bisect import bisect_right

from .engine import CombatEngine
from .metadata import MetadataTimeline
from .model import ObjectRef
from .quest_probe import inspect_notice
from .identity_fields import spawn_name
from .damage_policy import dps_damage, dps_total

SUPPORTED_CLASSIC = 'b2a87ec9000caa7667677d22f51859c449f4bb686f10b876370be7b861243332'
# Old recordings keep their original source hash. New-client packet layout was
# checked offline; live validation is recorded separately in the native profile.
SUPPORTED_CLASSICS = frozenset({SUPPORTED_CLASSIC,
    'b434e9e245a1ba02a71fefb360c5a25b6063b616a474da4ba0fca4867ad7f3e3',
    'dd25110b8c1e7e788a4df5d329567bedd21cefcf5e87379ba0076ae055464f03',
    '42e3e86bea24fe4f920ec311fdde3d35a44a735922014e0c2852fb4d766db888'})
RULE_VERSION = 15
# Closed without a recognized clear notice: time ends at the last player hit.
LAST_HIT_END_REASONS = frozenset({'left_quest_without_clear', 'clear_by_result'})
TIMED_GAP_FLAGS = {'binding_gap', 'identity_context_binding_reset'}
# This adjacent pair was observed only for 1132. Other observed return layouts
# have their own scoped rules; incapacitation alone is not a universal end.
FAILURE_RETURN_QUESTS = frozenset({1132})
EXTREME_QUESTS = frozenset({1025, 1027})
STORY_DUEL = 939
# Team room (503) and my room (505) load like quests but are not quests.
NON_QUEST_IDS = frozenset({503, 505})
# Success notice burst, independent of the quest ID/name catalog: 0b:26 (24
# bytes), then any notices, then 0b:11, all with consecutive sequence numbers
# within 50 ms. Every 0b:26 burst in the recordings so far has this form; what
# lies between differs per quest (nothing, an object spawn, 0b:ed/0b:f0, the
# Divide result). Neither 0b:26 nor 0b:11 alone authorizes closing.
CLEAR_START = ((0xb, 0x26), 24)
CLEAR_END = (0xb, 0x11)
CLEAR_MAX_EVENTS = 16
# Divide: every stage sends 0b:fc; only the final stage also sends 0b:ff.
DIVIDE_RESULT = (0xb, 0xfc)
DIVIDE_FINAL_MARK = (0xb, 0xff)
# The Divide final result arrives after a ~16 s defeat cut-scene and a map
# transfer; its time ends at the last player hit (the defeating blow) instead.
DIVIDE_KILL_WINDOW_SECONDS = 60
UNMATCHED_LIMIT = 8


def notice_shape(events):
    return ' '.join(f'{e.packet_id[0]:02x}:{e.packet_id[1]:02x}/{e.packet_size}' for e in events)


def player_hits(report):
    """Included hits dealt by players (pets count for their owner)."""
    return sum(actor['hits_dealt'] for actor in report.get('actors', []) if actor['kind'] == 'player')


class ClearNotice:
    """Generic success burst; a 0b:26 burst that does not qualify is reported in `unmatched`."""
    def __init__(self, frequency):
        self.frequency = frequency
        self.divide_final = False
        self.unmatched = None
        self.reset()

    def reset(self):
        self.events = []

    def _reject(self, reason):
        if self.events:
            first = self.events[0]
            self.unmatched = {'sequence': first.sequence, 'qpc': first.qpc,
                              'shape': notice_shape(self.events), 'reason': reason}
        self.reset()

    def feed(self, event):
        self.divide_final = False  # Set with a returned match of the Divide final layout.
        self.unmatched = None      # Set when a started burst ends without a clear.
        shape = (event.packet_id, event.packet_size)
        if self.events and (event.sequence != self.events[-1].sequence + 1 or
                            not 0 <= event.qpc - self.events[0].qpc <= self.frequency // 20):
            self._reject('incomplete')
        if shape == CLEAR_START:
            if self.events:
                self._reject('restarted')
            self.events = [event]
            return None
        if not self.events:
            return None
        if shape == ((8, 0xb), 192):
            name, _, status = spawn_name(event)
            if (len(event.prefix) < 20 or ObjectRef.from_packet(event.prefix, 8).entity_type != 6
                    or status != 'complete' or not name):
                self.events.append(event)
                self._reject('unexpected_spawn')
                return None
        self.events.append(event)
        if event.packet_id == CLEAR_END:
            ids = {e.packet_id for e in self.events}
            if DIVIDE_RESULT in ids and DIVIDE_FINAL_MARK not in ids:
                self._reject('divide_intermediate_stage')
                return None
            self.divide_final = DIVIDE_RESULT in ids
            sequences = [e.sequence for e in self.events]
            self.reset()
            return sequences
        if len(self.events) > CLEAR_MAX_EVENTS:
            self._reject('too_long')
        return None


class CampshipReturn:
    """1130 return; Extreme returns additionally require a failure notice."""
    def __init__(self, frequency):
        self.frequency = frequency
        self.reset()

    def reset(self):
        self.transfer = self.marker = self.failure = None

    def feed(self, event, quest):
        if quest not in {1130, *EXTREME_QUESTS}:
            self.reset()
            return None
        if quest in EXTREME_QUESTS and event.packet_id == (0xb, 0x27) and event.packet_size == 48:
            self.reset()
            self.failure = event
            return None
        if event.packet_id == (3, 0):
            failure = self.failure
            self.reset()
            if quest in EXTREME_QUESTS and (failure is None or failure.sequence >= event.sequence or
                    not 0 <= event.qpc - failure.qpc <= 30 * self.frequency):
                return None
            if (event.packet_size == 84 and len(event.prefix) == 84
                    and ObjectRef.from_packet(event.prefix, 8).entity_type == 5
                    and ObjectRef.from_packet(event.prefix, 8).object_id
                    and ObjectRef.from_packet(event.prefix, 20).entity_type == 4
                    and ObjectRef.from_packet(event.prefix, 20).object_id):
                self.transfer = event
                self.failure = failure
            return None
        if self.transfer is None:
            return None
        if not 0 <= event.qpc - self.transfer.qpc <= self.frequency:
            self.reset()
            return None
        if event.packet_id == (8, 0xb) and event.packet_size == 168 and len(event.prefix) >= 0x44:
            name, _, status = spawn_name(event)
            if (ObjectRef.from_packet(event.prefix, 8).entity_type == 6
                    and name == 'oa_campship_exit' and status == 'complete'):
                self.marker = event
        if event.packet_id == (0xb, 0x21):
            sequences = None
            if (event.packet_size == 12 and self.marker is not None
                    and self.transfer.sequence < self.marker.sequence < event.sequence):
                sequences = [self.transfer.sequence, self.marker.sequence, event.sequence]
                if quest in EXTREME_QUESTS:
                    sequences.insert(0, self.failure.sequence)
            self.reset()
            return sequences
        return None


class QuestBucket:
    def __init__(self, owner, number, start, kind, world=None, quest=None, partial=False):
        self.owner, self.number, self.start, self.kind = owner, number, start, kind
        self.quest_number = 1 + sum(b.kind == 'quest' for b in owner.buckets) if kind == 'quest' else None
        self.world, self.quest, self.partial = world, quest, partial
        self.end = self.reason = self.result_qpc = None
        self.start_sequence = self.end_sequence = self.result_sequence = None
        self.clear_pair_sequences = None
        self.clear_notice_sequences = None
        self.failure_notice_sequence = None
        self.failure_return_pair_sequences = None
        self.campship_return_sequences = None
        self.divide_final = False
        self.last_player_hit_qpc = None
        self.unmatched_clear_notices = []
        self.local_flags = set()
        self.engine = CombatEngine(owner.idle_seconds)
        # The parent stream validates global sequence continuity; a logical
        # interval legitimately begins at a record number greater than one.
        self.engine.begin_segment(owner.capture_id, first_sequence=None)
        self.timeline = MetadataTimeline()
        self.timeline.events = owner.identities
        self.timeline.seed(start, owner.frequency, self.engine)

    @property
    def key(self):
        return f'{self.owner.capture_id}#quest-{self.number}'

    def feed(self, event):
        self.timeline.events = self.owner.identities
        self.timeline.before(event, self.engine)
        audit = self.engine.feed(event)
        if audit and audit['included_in_damage'] and audit['credited_source']['kind'] == 'player':
            self.last_player_hit_qpc = max(event.qpc, self.last_player_hit_qpc or event.qpc)

    def time_end(self):
        """Divide final: the defeating blow, not the result after the cut-scene.

        A quest left without a recognized clear notice ends its time at the
        last player hit, so walking out does not dilute the DPS.
        """
        if self.end is None or self.last_player_hit_qpc is None or self.last_player_hit_qpc > self.end:
            return None, None
        if self.divide_final:
            if self.end - self.last_player_hit_qpc <= DIVIDE_KILL_WINDOW_SECONDS * self.owner.frequency:
                return self.last_player_hit_qpc, 'last_player_hit_before_divide_final_clear'
            return None, None
        if self.kind == 'quest' and self.reason in LAST_HIT_END_REASONS:
            return self.last_player_hit_qpc, 'last_player_hit_without_clear_notice'
        return None, None

    def report(self):
        through = min(self.owner.through, self.end) if self.end is not None else self.owner.through
        self.engine.observe_time(through, self.owner.frequency)
        kill_qpc, kill_evidence = self.time_end()
        if kill_qpc is not None:
            through = kill_qpc
        result = self.engine.snapshot()
        timing = result['timing']
        # Do not advance the attribution timeline or finish the engine here:
        # late-published damage must still use identities at the hit's own QPC.
        for span in timing['spans']:
            span['end_qpc'] = max(span['first_damage_qpc'], through)
            span['end_evidence'] = kill_evidence or (self.reason if self.end is not None else 'latest_observed_qpc')
        elapsed = sum((s['end_qpc'] - s['first_damage_qpc']) / s['qpc_frequency'] for s in timing['spans'])
        timing.update(elapsed_seconds=elapsed, dps=dps_total(result) / elapsed if elapsed else None,
                      quest_end_detection=self.reason or 'quest_measurement_in_progress')
        for group in [*result['actors'], *result['attacks'], *result['roles'].values()]:
            group['dps'] = dps_damage(group) / elapsed if elapsed else None
        # Only intervals overlapping an observation gap (lost binding until
        # the next world notice) are suspended; later quests are not.
        gaps = [gap for gap in self.owner.gaps if (self.end is None or self.end >= gap[0])
                and (gap[1] is None or self.start < gap[1])]
        result['quest_measurement'] = {'id': self.key, 'number': self.quest_number or self.number,
            'interval_number': self.number, 'kind': self.kind,
            'world_candidate': self.world, 'quest_candidate': self.quest, 'start_qpc': self.start,
            'end_qpc': self.end, 'end_reason': self.reason, 'result_qpc': self.result_qpc,
            'started_mid_quest': self.partial, 'rule_version': RULE_VERSION,
            'experimental': True, 'all_quest_types_verified': False,
            'rules_suspended': self.owner.hard_suspended or bool(gaps),
            'observation_gap_qpc': gaps[0][0] if gaps else None,
            'source_sha256': self.owner.source_sha256,
            'start_notice_sequence': self.start_sequence, 'end_notice_sequence': self.end_sequence,
            'clear_pair_sequences': self.clear_pair_sequences, 'result_notice_sequence': self.result_sequence,
            'clear_notice_sequences': self.clear_notice_sequences,
            'time_end_qpc': kill_qpc, 'time_end_evidence': kill_evidence,
            'failure_notice_sequence': self.failure_notice_sequence,
            'failure_return_pair_sequences': self.failure_return_pair_sequences,
            'campship_return_sequences': self.campship_return_sequences,
            'unmatched_clear_notices': self.unmatched_clear_notices,
            'stream_finalized': self.owner.finalized, 'capture_id': self.owner.capture_id}
        result['quality']['flags'] = sorted(set(result['quality']['flags']) | self.owner.flags | self.local_flags)
        result['quality']['per_capture'][self.owner.capture_id] = sorted(
            set(result['quality']['per_capture'].get(self.owner.capture_id, [])) | self.owner.flags | self.local_flags)
        return result


class QuestSession:
    def __init__(self, capture_id, start_qpc, frequency, source_sha256, idle_seconds=10):
        self.capture_id, self.start, self.frequency = capture_id, start_qpc, frequency
        self.idle_seconds = idle_seconds
        self.source_sha256 = source_sha256
        self.supported = source_sha256 in SUPPORTED_CLASSICS
        self.suspended = False
        self.hard_suspended = self.timed_suspended = False
        self.gaps = []  # [lost_binding_qpc, resumed_qpc or None]
        self.identities = []
        self.position = 0
        self.through = start_qpc
        self.finalized = False
        self.flags = set()
        self.raw_flags = set()
        self.buckets = []
        self.seeded = False
        self.active = self.last_quest = None
        self.last_failure_return_prefix = None
        self.campship_return = CampshipReturn(frequency)
        self.clear_notice = ClearNotice(frequency)

    def failure_return_pair(self, prefix, event, quest):
        return (quest in FAILURE_RETURN_QUESTS and prefix is not None
                and prefix.packet_id == (0xb, 0x21) and prefix.packet_size == 12
                and event.packet_id == (0xb, 0x27) and event.packet_size == 120
                and event.sequence == prefix.sequence + 1
                and 0 <= event.qpc - prefix.qpc <= self.frequency // 20)

    @staticmethod
    def level(event):
        if event.packet_id != (3, 0x24) or len(event.prefix) < 120:
            return None
        value = inspect_notice(event)
        fields = [value[k] for k in ('initial_map_object_candidate', 'world_object_candidate',
                                     'quest_object_candidate', 'party_object_candidate')]
        if [entry['entity_type'] for entry in fields] != [5, 16, 11, 13]:
            return None
        if ObjectRef.from_packet(event.prefix, 20).entity_type != 4:
            return None
        world, quest = fields[1]['object_id'], fields[2]['object_id']
        if bool(world) != bool(fields[0]['object_id']):
            return None  # Mixed zero/nonzero world and map: unknown layout/state.
        if quest in NON_QUEST_IDS:
            return 0, quest  # Measured like the lobby: outside any quest.
        return (world, quest) if quest else None

    def _new(self, qpc, kind, world=None, quest=None, partial=False):
        bucket = QuestBucket(self, len(self.buckets) + 1, qpc, kind, world, quest, partial)
        self.buckets.append(bucket)
        self.active = bucket
        if kind == 'quest':
            self.last_quest = bucket
        return bucket

    def _close(self, qpc, reason, sequence=None):
        if self.active is not None and self.active.end is None:
            self.active.end, self.active.reason = qpc, reason
            self.active.end_sequence = sequence

    def _notice(self, event):
        if self.supported and event.packet_id == (0xff, 1):
            # This locally generated journal marker timestamps the lost
            # binding. Do not invalidate already completed earlier quests.
            self.timed_suspended = self.suspended = True
            self.last_failure_return_prefix = None
            self.campship_return.reset()
            self.clear_notice.reset()
            if not self.gaps or self.gaps[-1][1] is not None:
                self.gaps.append([event.qpc, None])
            self.active.local_flags.update(TIMED_GAP_FLAGS)
            self._close(event.qpc, 'observation_gap', event.sequence)
            self._new(event.qpc, 'outside_quest').local_flags.update(TIMED_GAP_FLAGS)
            return
        level = self.level(event) if self.supported and not self.hard_suspended else None
        if level is not None and self.timed_suspended:
            # A world notice after the binding returned (e.g. re-login from the
            # title screen) is a fresh, verified boundary: resume automatic
            # intervals from here. Data in between stays in the gap interval.
            self.timed_suspended = False
            self.suspended = self.hard_suspended
            if self.gaps and self.gaps[-1][1] is None:
                self.gaps[-1][1] = event.qpc
        if not self.supported or self.suspended:
            return
        if level is not None:
            world, quest = level
            self.last_failure_return_prefix = None
            self.campship_return.reset()
            self.clear_notice.reset()
            if world:
                if self.active.kind == 'quest' and (self.active.world, self.active.quest) == level:
                    return  # Repeated notification in the same live instance.
                if (self.active.kind in {'after_clear', 'after_failure'}
                        and (self.active.world, self.active.quest) == level):
                    return  # A same-world load after completion is not a new attempt.
                self._close(event.qpc, 'new_world', event.sequence)
                self._new(event.qpc, 'quest', world, quest).start_sequence = event.sequence
            else:
                self._close(event.qpc, 'left_quest_without_clear' if self.active.kind == 'quest' else 'outside_interval_ended', event.sequence)
                self._new(event.qpc, 'outside_quest').start_sequence = event.sequence
            return
        clear_sequences = self.clear_notice.feed(event)
        unmatched = self.clear_notice.unmatched
        if unmatched and len(self.active.unmatched_clear_notices) < UNMATCHED_LIMIT:
            # Kept for finding success layouts this rule does not yet cover.
            self.active.unmatched_clear_notices.append(unmatched)
        if clear_sequences and self.active.kind == 'quest':
            world, quest = self.active.world, self.active.quest
            self.active.clear_notice_sequences = clear_sequences
            self.active.divide_final = self.clear_notice.divide_final
            self.active.clear_pair_sequences = [clear_sequences[0], clear_sequences[-1]]
            self._close(event.qpc, 'clear_candidate', event.sequence)
            self._new(event.qpc, 'after_clear', world, quest).start_sequence = event.sequence
            return
        return_sequences = self.campship_return.feed(event, self.active.quest)
        if return_sequences and self.active.kind == 'quest':
            world, quest = self.active.world, self.active.quest
            self.active.campship_return_sequences = return_sequences
            self.last_failure_return_prefix = None
            self._close(event.qpc, 'failure_return_candidate', event.sequence)
            self._new(event.qpc, 'after_failure', world, quest).start_sequence = event.sequence
            return
        if event.packet_id == (0xb, 0x21):
            self.last_failure_return_prefix = event
        elif event.packet_id == (0xb, 0x27):
            prefix, self.last_failure_return_prefix = self.last_failure_return_prefix, None
            if (self.active.kind == 'quest' and self.active.quest == STORY_DUEL
                    and event.packet_size == 120):
                world, quest = self.active.world, self.active.quest
                self.active.failure_notice_sequence = event.sequence
                self._close(event.qpc, 'failure_candidate', event.sequence)
                self._new(event.qpc, 'after_failure', world, quest).start_sequence = event.sequence
            elif (self.active.kind == 'quest'
                    and self.failure_return_pair(prefix, event, self.active.quest)):
                world, quest = self.active.world, self.active.quest
                self.active.failure_return_pair_sequences = [prefix.sequence, event.sequence]
                self._close(event.qpc, 'failure_return_candidate', event.sequence)
                self._new(event.qpc, 'after_failure', world, quest).start_sequence = event.sequence
        elif event.packet_id == (0xb, 0x14) and self.last_quest is not None:
            if self.last_quest.reason == 'clear_candidate' and self.active.kind == 'after_clear':
                self.last_quest.result_qpc = event.qpc
                self.last_quest.result_sequence = event.sequence
                self.last_quest.reason = 'clear_candidate_with_result'
            elif (self.last_quest.reason == 'left_quest_without_clear' and self.active.kind == 'outside_quest'
                    and self.active.start == self.last_quest.end):
                # Quest results arrive on the campship only after a completed
                # quest: a clear whose notice this rule did not recognize.
                self.last_quest.result_qpc = event.qpc
                self.last_quest.result_sequence = event.sequence
                self.last_quest.reason = 'clear_by_result'
            # No matching clear pair: keep timing open instead of inventing
            # an exact clear instant from a delayed return-to-campship result.

    def update(self, identities, damages, through, *, end_qpc=None, flags=()):
        if through < self.through:
            raise ValueError('quest publication clock decreased')
        self.identities = identities
        self.raw_flags.update(flags)
        localized = any(event.packet_id == (0xff, 1) for event in identities)
        self.flags = self.raw_flags - TIMED_GAP_FLAGS if localized else self.raw_flags.copy()
        self.hard_suspended = any(flag != 'zero_source_or_attack_id' for flag in self.flags)
        self.suspended = self.hard_suspended or self.timed_suspended
        if not self.seeded:
            level = None
            failure_prefix = None
            terminal_kind = None
            while self.position < len(identities) and identities[self.position].qpc <= self.start:
                event = identities[self.position]
                clear_sequences = self.clear_notice.feed(event)
                return_sequences = self.campship_return.feed(event, level[1] if level and level[0] else None)
                if event.packet_id == (0xff, 1):
                    self.campship_return.reset()
                    self.clear_notice.reset()
                    level, failure_prefix, terminal_kind = None, None, None
                    self.timed_suspended = self.suspended = True
                elif self.supported and not self.hard_suspended and (candidate := self.level(event)) is not None:
                    self.campship_return.reset()
                    self.clear_notice.reset()
                    if candidate != level:
                        terminal_kind = None
                    level = candidate
                    failure_prefix = None
                    self.timed_suspended = False
                    self.suspended = self.hard_suspended
                elif event.packet_id == (0xb, 0x21):
                    failure_prefix = event
                elif event.packet_id == (0xb, 0x27):
                    if (terminal_kind is None and level and level[0] and
                            (self.failure_return_pair(failure_prefix, event, level[1]) or
                             level[1] == STORY_DUEL and event.packet_size == 120)):
                        terminal_kind = 'after_failure'
                    failure_prefix = None
                if clear_sequences and level and level[0] and terminal_kind is None:
                    terminal_kind = 'after_clear'
                if (return_sequences and terminal_kind is None and self.supported
                        and not self.suspended and level and level[0]):
                    terminal_kind = 'after_failure'
                self.position += 1
            # A paired notification can straddle recording start. Keep its
            # prefix, with the same sequence/time checks as live observation.
            self.last_failure_return_prefix = failure_prefix
            if level and level[0]:
                self._new(self.start, terminal_kind or 'quest', *level, partial=True)
            else:
                self._new(self.start, 'outside_quest')
            self.seeded = True
        upper = min(through, end_qpc) if end_qpc is not None else through
        while self.position < len(identities) and identities[self.position].qpc <= upper:
            self._notice(identities[self.position])
            self.position += 1
        self.through = through
        starts = [bucket.start for bucket in self.buckets]
        for event in damages:
            if event.frequency != self.frequency or event.qpc < self.start or event.qpc > upper:
                raise ValueError('quest damage lies outside published capture bounds')
            self.buckets[bisect_right(starts, event.qpc) - 1].feed(event)
        if end_qpc is not None:
            self._close(end_qpc, 'capture_stopped')
            self.finalized = True

    def reports(self):
        return [bucket.report() for bucket in self.buckets]

    def view(self):
        reports = self.reports()
        quests = [r for r in reports if r['quest_measurement']['kind'] == 'quest']
        return {'supported': self.supported, 'suspended': self.suspended, 'experimental': True,
                'current': quests[-1] if quests else None,
                # An outside interval is kept only when players dealt damage in it;
                # heals, damage taken and excluded values alone are discarded.
                'history': [r for r in reports if r['quest_measurement']['end_qpc'] is not None
                            and (r['quest_measurement']['kind'] == 'quest' or player_hits(r))],
                'outside_records': sum(r['counts']['records'] for r in reports if r['quest_measurement']['kind'] != 'quest'),
                'outside_player_hits': sum(player_hits(r) for r in reports if r['quest_measurement']['kind'] != 'quest'),
                'all_records': sum(r['counts']['records'] for r in reports)}
