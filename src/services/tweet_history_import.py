"""
다른 장비에서 수집한 과거 수집 결과 가져오기 (tweet_scrapper_history 작업 폴더 합치기)

다른 장비(예: GCS 인증이 없는 맥북에서 --no-gcs 로 수집)의 tweet_history 폴더(state/ 와 일자 폴더)를
이 장비의 작업 폴더(기본 data/tweet_history)에 합칩니다. 합친 뒤 같은 범위를 tweet_scrapper_history --execute 로
실행하면 ok 건은 다시 검색하지 않고 로컬 파일로 GCS 에 반영합니다.
상태 파일을 통째로 덮어쓰면 이 장비에서 수집한 기록이 사라지므로, 유저·일자별로 합칩니다.

일자별 합치기 (유저마다, source 상태 파일의 각 일자)
  - target 에 그 일자 기록이 없으면 source 항목을 채택합니다. (신규)
  - 답글 포함 여부(include_replies, 키가 없으면 False)가 다르면 충돌입니다. (target 유지)
  - 내용(status, posts, include_replies, gcs)이 같으면 변화 없음입니다.
  - 그 밖에는 더 끝난 쪽(entry_stage)을 채택합니다. source 가 더 끝났으면 갱신, target 이 더 끝났으면 변화 없음.
      GCS 에 반영함(gcs 가 none 이 아님) > 수집이 끝남(ok·empty) > 다시 수집해야 함(incomplete·error)
    같은 단계인데 내용이 다르면 충돌입니다. (target 유지)
  - 채택한 항목이 ok 이면 source/{yyyymmdd}/{user}_posts.json 을 target 으로 복사합니다.
      - source 파일이 없거나 읽지 못하면 그 일자는 상태도 채택하지 않습니다. (건너뜀)
      - target 에 같은 파일이 있고 게시글이 같으면 복사하지 않고 상태만 채택합니다.
        게시글이 다르거나 target 파일을 읽지 못하면 충돌입니다. (상태·파일 모두 target 유지, 덮어쓰지 않음)
    empty 는 게시글 파일이 없는 것이 정상입니다.
  - 상태 파일 형식이 깨졌거나 user 값이 파일 이름과 다르면(source·target 모두) 그 유저는 건너뜁니다.

쓰기 (--execute 일 때만. 없으면 미리보기로 아무것도 쓰지 않고 할 일만 로그로 남김)
  - target 의 run.lock 을 flock 으로 잠급니다. (scripts/run_tweet_scrapper_history.sh 와 같은 파일)
    다른 실행이 잠그고 있으면 아무것도 하지 않고 종료 코드 1 입니다.
  - 유저마다 바꿀 일자가 있을 때만: target 상태 파일 백업(state/{user}.json.bak_{UTC 시각}) -> 게시글 파일 복사
    -> 상태 파일 저장(임시 파일에 쓴 뒤 교체). 게시글 파일을 먼저 쓰므로 중간에 끊겨도 상태가 없는 파일을 가리키지 않습니다.
    (배치는 state/{user}.json 만 읽으므로 백업 파일은 배치에 영향이 없습니다)

종료 코드: 충돌·건너뜀(오류)이 없으면 0, 하나라도 있으면 1 (충돌·건너뜀이 아닌 일자는 반영함), 인자 오류 1
"""
import os
import sys
import site
import json
import errno
import fcntl
import shutil
import logging
import argparse
from collections import Counter
from dataclasses import dataclass, field

src_path = os.path.dirname(__file__)
pjt_home_path = os.path.join(src_path, os.pardir, os.pardir)
pjt_home_path = os.path.abspath(pjt_home_path)
site.addsitedir(pjt_home_path)

from src.services import tweet_scrapper_history as hist

# --- 로거 설정 (tweet_scrapper_history 와 같은 형식) ---
logger = logging.getLogger(__file__)
formatter = logging.Formatter('%(asctime)s [%(levelname)s] %(filename)s %(lineno)d: %(message)s', datefmt='%Y-%m-%d %H:%M:%S')
logger.setLevel(logging.INFO)
stream_log = logging.StreamHandler(sys.stdout)
stream_log.setFormatter(formatter)
logger.addHandler(stream_log)

# scripts/run_tweet_scrapper_history.sh 가 flock 하는 잠금 파일 ({work_dir}/run.lock)
LOCK_FILE_NAME = "run.lock"
# 상태 파일 백업 이름: {user}.json.bak_{UTC 시각} (배치는 state/{user}.json 만 읽음)
BACKUP_SUFFIX = ".bak_"
BACKUP_TIME_FORMAT = "%Y%m%dT%H%M%SZ"

# --- 유저·일자 1건의 판정 (judge_entry, plan_user) ---
RESULT_NEW = "new"            # target 에 기록이 없어 source 항목을 채택
RESULT_UPDATE = "update"      # source 항목이 더 끝나 target 항목을 바꿈
RESULT_SAME = "same"          # 내용이 같아 그대로 둠
RESULT_KEEP = "keep"          # target 항목이 더 끝나 그대로 둠 (변화 없음으로 셈)
RESULT_CONFLICT = "conflict"  # 충돌. 상태·파일 모두 target 유지
RESULT_SKIPPED = "skipped"    # source 게시글 파일을 읽지 못하거나 복사하지 못해 채택하지 않음 (오류)
ADOPTED_RESULTS = (RESULT_NEW, RESULT_UPDATE)
PROBLEM_RESULTS = (RESULT_CONFLICT, RESULT_SKIPPED)
RESULT_LABELS = {RESULT_NEW: "채택(신규)", RESULT_UPDATE: "채택(갱신, source 가 더 끝남)", RESULT_SAME: "변화 없음",
                 RESULT_KEEP: "변화 없음(target 이 더 끝남)", RESULT_CONFLICT: "충돌", RESULT_SKIPPED: "건너뜀"}

# --- 상태 항목이 얼마나 끝났는지 (entry_stage) ---
STAGE_RETRY = 1       # incomplete·error: 다시 수집해야 함
STAGE_COLLECTED = 2   # ok·empty: 수집이 끝남 (GCS 미반영)
STAGE_REFLECTED = 3   # gcs 가 none 이 아님: GCS 에 반영함 (uploaded·skipped·merged)


# ============================================================
# 판단 로직 (순수 함수)
# ============================================================

def entry_stage(entry: dict) -> int:
    """상태 항목이 얼마나 끝났는지. 클수록 더 끝난 항목입니다. (STAGE_REFLECTED > STAGE_COLLECTED > STAGE_RETRY)"""
    if (entry.get("gcs") or hist.GCS_NONE) != hist.GCS_NONE:
        return STAGE_REFLECTED
    if entry.get("status") in (hist.STATUS_OK, hist.STATUS_EMPTY):
        return STAGE_COLLECTED
    return STAGE_RETRY


def entry_content(entry: dict) -> tuple:
    """
    충돌 판단에 쓰는 내용 (status, posts, include_replies, gcs).
    include_replies 가 없으면 False(배치의 recorded_include_replies), gcs 가 없으면 none 으로 봅니다.
    updated_at, detail, compare 는 비교하지 않습니다.
    """
    return (entry.get("status"), entry.get("posts"), hist.recorded_include_replies(entry),
            entry.get("gcs") or hist.GCS_NONE)


def describe_entry(entry: dict) -> str:
    """로그용 항목 요약 (예: ok 3건 GCS none 답글 제외)"""
    status, posts, include_replies, gcs = entry_content(entry)
    return f"{status} {posts}건 GCS {gcs} 답글 {'포함' if include_replies else '제외'}"


def judge_entry(source_entry: dict, target_entry) -> tuple:
    """
    source 항목과 target 항목(없으면 None)을 비교해 상태 항목을 어떻게 할지 정합니다. (게시글 파일은 보지 않음)
    - target 없음 -> new
    - 답글 포함 여부가 다름 -> conflict
    - 내용(entry_content)이 같음 -> same
    - source 가 더 끝남(entry_stage) -> update, target 이 더 끝남 -> keep
    - 같은 단계인데 내용이 다름 -> conflict
    :return: (판정, 사유). new·same 의 사유는 None, update·keep 의 사유는 두 항목 요약
    """
    if target_entry is None:
        return RESULT_NEW, None
    detail = f"source [{describe_entry(source_entry)}], target [{describe_entry(target_entry)}]"
    if hist.recorded_include_replies(source_entry) != hist.recorded_include_replies(target_entry):
        return RESULT_CONFLICT, f"답글 포함 여부가 다름 ({detail})"
    if entry_content(source_entry) == entry_content(target_entry):
        return RESULT_SAME, None
    source_stage, target_stage = entry_stage(source_entry), entry_stage(target_entry)
    if source_stage > target_stage:
        return RESULT_UPDATE, detail
    if source_stage < target_stage:
        return RESULT_KEEP, detail
    return RESULT_CONFLICT, f"같은 단계인데 내용이 다름 ({detail})"


# ============================================================
# 로컬 파일
# ============================================================

def check_state_file(path: str, user: str):
    """
    상태 파일 형식을 검사합니다. 배치의 load_state 는 형식이 깨진 파일을 기록 없음으로 보지만,
    가져오기에서 그렇게 보면 target 기록을 덮어쓰거나 깨진 source 를 빈 것으로 넘기게 되므로 오류로 봅니다.
    - {"user": 파일 이름의 유저, "dates": {yyyymmdd: 항목}} 형식
    - 항목은 dict 이고 status 는 ok·empty·incomplete·error, gcs 는 없거나 none·uploaded·skipped·merged
    :return: 오류 사유. 문제가 없거나 파일이 없으면 None
    """
    if not os.path.exists(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            obj = json.load(f)
    except (OSError, UnicodeDecodeError, ValueError) as e:
        return f"상태 파일을 읽지 못함 ({e})"
    if not isinstance(obj, dict):
        return "상태 파일 형식이 올바르지 않음 (최상위가 dict 가 아님)"
    if obj.get("user") != user:
        return f"상태 파일의 user 값({obj.get('user')!r})이 파일 이름의 유저({user})와 다름"
    dates = obj.get("dates")
    if not isinstance(dates, dict):
        return "상태 파일 형식이 올바르지 않음 (dates 가 dict 가 아님)"
    for ymd, entry in dates.items():
        try:
            hist.parse_ymd(ymd)
        except ValueError:
            return f"상태 파일의 일자 키가 yyyymmdd 형식이 아님: {ymd!r}"
        if not isinstance(entry, dict):
            return f"상태 파일의 {ymd} 항목이 dict 가 아님"
        if entry.get("status") not in hist.STATUSES:
            return f"상태 파일의 {ymd} 항목 status 값이 올바르지 않음: {entry.get('status')!r}"
        if entry.get("gcs") is not None and entry.get("gcs") not in hist.GCS_RESULTS:
            return f"상태 파일의 {ymd} 항목 gcs 값이 올바르지 않음: {entry.get('gcs')!r}"
    return None


def read_posts_file(path: str) -> tuple:
    """
    게시글 파일({"data": [...]})을 읽습니다. 배치의 load_local_posts 와 같은 기준(parse_posts_bytes)으로 읽되,
    사유를 보고하려고 없음과 형식 오류를 나눕니다.
    :return: (게시글 목록, 사유). 읽지 못하면 게시글 목록이 None
    """
    if not os.path.exists(path):
        return None, "게시글 파일 없음"
    try:
        with open(path, "rb") as f:
            return hist.parse_posts_bytes(f.read()), None
    except (OSError, hist.PostsFormatError) as e:
        return None, f"게시글 파일을 읽지 못함 ({e})"


def discover_users(source_dir: str) -> tuple:
    """
    source 의 state/ 에서 유저 상태 파일({user}.json, user 는 USERNAME_PATTERN)을 찾습니다.
    백업({user}.json.bak_*), 임시 파일, 파일럿 백업({user}.pilot_*.json) 같은 다른 파일은 무시합니다.
    :return: (유저 목록(이름순), 무시한 파일 이름 목록)
    """
    state_dir = os.path.join(source_dir, hist.STATE_DIR_NAME)
    users, ignored = [], []
    for name in sorted(os.listdir(state_dir)):
        stem = name[:-len(".json")] if name.endswith(".json") else None
        if stem and hist.USERNAME_PATTERN.match(stem) and os.path.isfile(os.path.join(state_dir, name)):
            users.append(stem)
        else:
            ignored.append(name)
    return users, ignored


def backup_state_file(path: str, stamp: str) -> str:
    """상태 파일을 같은 폴더의 {user}.json.bak_{stamp} 로 복사합니다. 같은 이름이 있으면 _1, _2 를 붙입니다."""
    backup = f"{path}{BACKUP_SUFFIX}{stamp}"
    n = 1
    while os.path.exists(backup):
        backup = f"{path}{BACKUP_SUFFIX}{stamp}_{n}"
        n += 1
    shutil.copy2(path, backup)
    return backup


def acquire_lock(work_dir: str):
    """
    {work_dir}/run.lock 을 flock(LOCK_EX | LOCK_NB)으로 잠급니다. (scripts/run_tweet_scrapper_history.sh 와 같은 잠금)
    :return: 잠근 파일 객체 (닫으면 풀림). 다른 실행이 잠그고 있으면 None
    :raise OSError: 잠금 파일을 열지 못하거나 그 밖의 잠금 오류
    """
    f = open(os.path.join(work_dir, LOCK_FILE_NAME), "a")
    try:
        fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as e:
        f.close()
        if e.errno in (errno.EWOULDBLOCK, errno.EAGAIN):
            return None
        raise
    return f


# ============================================================
# 합치기 계획과 반영
# ============================================================

@dataclass
class DateDecision:
    ymd: str
    result: str               # RESULT_*
    reason: str = None        # 갱신·target 유지·충돌·건너뜀 사유
    entry: dict = None        # 채택할 source 항목 (new·update)
    posts: list = None        # target 으로 복사할 게시글 (복사가 필요할 때만)


@dataclass
class UserPlan:
    user: str
    error: str = None                                  # 유저를 건너뛴 사유 (상태 파일 오류 등)
    target_exists: bool = False                        # target 상태 파일이 있는지
    target_entries: dict = field(default_factory=dict)
    decisions: list = field(default_factory=list)      # DateDecision (일자 순)
    apply_error: str = None                            # --execute 반영 중 오류 (백업·상태 저장 실패)

    def counts(self) -> Counter:
        counts = Counter({result: 0 for result in RESULT_LABELS})
        counts.update(d.result for d in self.decisions)
        return counts

    def adopted(self) -> list:
        return [d for d in self.decisions if d.result in ADOPTED_RESULTS]

    def planned_copies(self) -> int:
        """채택한 일자 중 게시글 파일을 복사할(--execute 뒤에는 복사한) 일자 수"""
        return sum(1 for d in self.adopted() if d.posts is not None)

    @property
    def has_problem(self) -> bool:
        return bool(self.error or self.apply_error or any(d.result in PROBLEM_RESULTS for d in self.decisions))


def plan_user(user: str, source_dir: str, target_dir: str) -> UserPlan:
    """
    유저 1명의 일자별 합치기 계획을 만듭니다. 아무것도 쓰지 않습니다. (모듈 설명의 일자별 합치기)
    """
    plan = UserPlan(user)
    source_path, target_path = hist.state_path(user, source_dir), hist.state_path(user, target_dir)
    if not os.path.exists(source_path):
        plan.error = f"source 에 상태 파일이 없음 ({source_path})"
        return plan
    for side, path in (("source", source_path), ("target", target_path)):
        error = check_state_file(path, user)
        if error:
            plan.error = f"{side} {error} ({path})"
            return plan

    source_entries = hist.load_state(source_path)
    plan.target_exists = os.path.exists(target_path)
    plan.target_entries = hist.load_state(target_path)

    for ymd in sorted(source_entries):
        source_entry = source_entries[ymd]
        result, reason = judge_entry(source_entry, plan.target_entries.get(ymd))
        decision = DateDecision(ymd, result, reason)
        if result in ADOPTED_RESULTS:
            decision.entry = dict(source_entry)
            if source_entry.get("status") == hist.STATUS_OK:
                check_posts_file(decision, user, source_dir, target_dir)
        plan.decisions.append(decision)
    return plan


def check_posts_file(decision: DateDecision, user: str, source_dir: str, target_dir: str):
    """
    채택하려는 ok 항목의 게시글 파일을 확인해 decision 을 고칩니다.
    - source 파일이 없거나 읽지 못함 -> 건너뜀 (상태도 채택하지 않음)
    - target 에 파일이 없음 -> 복사할 게시글을 decision.posts 에 넣음
    - target 에 같은 게시글의 파일이 있음 -> 복사하지 않고 상태만 채택
    - target 파일의 게시글이 다르거나 target 파일을 읽지 못함 -> 충돌 (덮어쓰지 않음)
    """
    source_file = hist.local_posts_path(user, decision.ymd, source_dir)
    target_file = hist.local_posts_path(user, decision.ymd, target_dir)
    source_posts, source_error = read_posts_file(source_file)
    if source_posts is None:
        decision.result, decision.entry = RESULT_SKIPPED, None
        decision.reason = f"source {source_error}: {source_file}"
        return
    if not os.path.exists(target_file):
        decision.posts = source_posts
        return
    target_posts, target_error = read_posts_file(target_file)
    if target_posts is None:
        decision.result, decision.entry = RESULT_CONFLICT, None
        decision.reason = f"target {target_error} - 덮어쓰지 않음: {target_file}"
    elif target_posts != source_posts:
        decision.result, decision.entry = RESULT_CONFLICT, None
        decision.reason = (f"target 게시글 파일 내용이 source 와 다름 (target {len(target_posts)}건, "
                           f"source {len(source_posts)}건) - 덮어쓰지 않음: {target_file}")


def apply_user(plan: UserPlan, target_dir: str, stamp: str) -> int:
    """
    계획대로 target 에 씁니다. 채택할 일자가 없으면 아무것도 쓰지 않습니다.
    순서: target 상태 파일 백업 -> 게시글 파일 복사 -> 상태 파일 저장(save_state, 임시 파일에 쓴 뒤 교체)
    - 백업에 실패하면 그 유저는 아무것도 쓰지 않습니다.
    - 게시글 파일 복사에 실패한 일자는 건너뜀으로 바꾸고 상태도 채택하지 않습니다.
    - 상태 저장에 실패하면 복사한 게시글 파일은 남지만 상태가 가리키지 않습니다. (배치는 기록 없는 일자를 다시 수집)
    오류는 plan.apply_error 와 decision 에 남깁니다.
    :return: 복사한 게시글 파일 수
    """
    tag = f"[{plan.user}]"
    if not plan.adopted():
        return 0
    path = hist.state_path(plan.user, target_dir)
    if plan.target_exists:
        try:
            backup = backup_state_file(path, stamp)
        except OSError as e:
            plan.apply_error = f"target 상태 파일을 백업하지 못해 이 유저는 반영하지 않음 ({e})"
            logger.error(f"{tag} {plan.apply_error}")
            return 0
        logger.info(f"{tag} target 상태 파일을 백업했습니다: {backup}")

    copied = 0
    for decision in plan.adopted():
        if decision.posts is None:
            continue
        posts_path = hist.local_posts_path(plan.user, decision.ymd, target_dir)
        try:
            hist.save_local_posts(posts_path, decision.posts)
        except OSError as e:
            decision.result, decision.entry = RESULT_SKIPPED, None
            decision.reason = f"게시글 파일을 복사하지 못함 ({e}): {posts_path}"
            logger.error(f"[{plan.user} {decision.ymd}] {decision.reason}")
            continue
        copied += 1

    adopted = plan.adopted()
    if not adopted:
        return copied
    entries = dict(plan.target_entries)
    entries.update({d.ymd: d.entry for d in adopted})
    try:
        hist.save_state(path, plan.user, entries)
    except OSError as e:
        plan.apply_error = (f"상태 파일을 저장하지 못함 ({e}). 복사한 게시글 파일 {copied}개는 남지만 "
                            f"상태 파일은 바뀌지 않았습니다: {path}")
        logger.error(f"{tag} {plan.apply_error}")
        for decision in adopted:
            decision.result, decision.entry = RESULT_SKIPPED, None
            decision.reason = "상태 파일을 저장하지 못해 채택하지 않음"
        return copied
    logger.info(f"{tag} 게시글 파일 {copied}개를 복사하고 상태 파일을 저장했습니다: {path} "
                f"(일자 {len(plan.target_entries)}건 -> {len(entries)}건)")
    return copied


def log_user_plan(plan: UserPlan, execute: bool):
    """유저별 판정 건수와 충돌·건너뜀(일자와 사유 한 줄씩), 갱신·target 유지 사유를 로그로 남깁니다."""
    tag = f"[{plan.user}]"
    if plan.error:
        logger.error(f"{tag} 이 유저는 건너뜁니다: {plan.error}")
        return
    counts = plan.counts()
    adopted = plan.adopted()
    statuses = Counter(d.entry.get("status") for d in adopted)
    copies = plan.planned_copies()
    verb = "반영" if execute else "반영 예정(미리보기)"
    msg = (f"{tag} source 일자 {len(plan.decisions)}건: 채택 신규 {counts[RESULT_NEW]}건, 갱신 {counts[RESULT_UPDATE]}건, "
           f"변화 없음 {counts[RESULT_SAME] + counts[RESULT_KEEP]}건 (같음 {counts[RESULT_SAME]}, "
           f"target 이 더 끝남 {counts[RESULT_KEEP]}), 충돌 {counts[RESULT_CONFLICT]}건, "
           f"건너뜀 {counts[RESULT_SKIPPED]}건 / {verb}: 일자 {len(adopted)}건 "
           f"[ok {statuses[hist.STATUS_OK]}, empty {statuses[hist.STATUS_EMPTY]}, "
           f"incomplete {statuses[hist.STATUS_INCOMPLETE]}, error {statuses[hist.STATUS_ERROR]}], "
           f"게시글 파일 복사 {copies}개")
    if adopted:
        msg += f", 채택 일자 {adopted[0].ymd} ~ {adopted[-1].ymd}"
    if plan.apply_error:
        msg += f" / 반영 오류: {plan.apply_error}"
    if plan.has_problem:
        logger.warning(msg)
    else:
        logger.info(msg)

    for decision in plan.decisions:
        if decision.result in PROBLEM_RESULTS:
            logger.warning(f"[{plan.user} {decision.ymd}] {RESULT_LABELS[decision.result]}: {decision.reason}"
                           f"{' (target 유지)' if decision.result == RESULT_CONFLICT else ''}")
        elif decision.result in (RESULT_UPDATE, RESULT_KEEP):
            logger.info(f"[{plan.user} {decision.ymd}] {RESULT_LABELS[decision.result]}: {decision.reason}")


@dataclass
class ImportSummary:
    exit_code: int = 0
    plans: list = field(default_factory=list)   # UserPlan (유저 순)
    copied: int = 0                              # 복사한 게시글 파일 수 (--execute)

    def counts(self) -> Counter:
        total = Counter({result: 0 for result in RESULT_LABELS})
        for plan in self.plans:
            if not plan.error:
                total.update(plan.counts())
        return total


def run_import(users: list, source_dir: str, target_dir: str, execute: bool = False, now=None) -> ImportSummary:
    """
    유저마다 합치기 계획을 만들고(plan_user), --execute 이면 target 에 씁니다(apply_user).
    잠금(run.lock)은 부르는 쪽(main)이 잡습니다.
    :param now: 백업 이름의 UTC 시각을 돌려주는 함수 (None 이면 hist.utc_now)
    """
    now = now or hist.utc_now
    stamp = now().strftime(BACKUP_TIME_FORMAT)
    mode = "실행" if execute else "미리보기"
    summary = ImportSummary()
    for user in users:
        try:
            plan = plan_user(user, source_dir, target_dir)
        except Exception as e:
            plan = UserPlan(user, error=f"계획 중 오류 ({hist.short_error(e)})")
            logger.error(f"[{user}] 합치기 계획 중 오류가 발생했습니다: {e}", exc_info=True)
        if execute and not plan.error:
            try:
                summary.copied += apply_user(plan, target_dir, stamp)
            except Exception as e:
                plan.apply_error = f"반영 중 오류 ({hist.short_error(e)})"
                logger.error(f"[{user}] 반영 중 오류가 발생했습니다: {e}", exc_info=True)
        log_user_plan(plan, execute)
        summary.plans.append(plan)

    counts = summary.counts()
    skipped_users = [plan.user for plan in summary.plans if plan.error]
    problem = any(plan.has_problem for plan in summary.plans)
    summary.exit_code = 1 if problem else 0
    msg = (f"가져오기 결과 ({mode}): 유저 {len(users)}명 (건너뛴 유저 {len(skipped_users)}명"
           f"{': ' + ', '.join(skipped_users) if skipped_users else ''}), "
           f"채택 신규 {counts[RESULT_NEW]}건, 갱신 {counts[RESULT_UPDATE]}건, "
           f"변화 없음 {counts[RESULT_SAME] + counts[RESULT_KEEP]}건, 충돌 {counts[RESULT_CONFLICT]}건, "
           f"건너뜀 {counts[RESULT_SKIPPED]}건, 게시글 파일 복사 "
           f"{summary.copied if execute else sum(plan.planned_copies() for plan in summary.plans)}개"
           f"{'' if execute else '(예정)'}")
    if problem:
        done = ("충돌·건너뜀이 아닌 일자는 반영했습니다." if execute
                else "--execute 로 실행하면 충돌·건너뜀이 아닌 일자는 반영합니다.")
        logger.warning(f"{msg} - 충돌·오류가 있어 종료 코드 1 입니다. {done} 충돌·건너뜀 일자는 target 을 그대로 둡니다.")
    else:
        logger.info(msg)
    if not execute:
        logger.info("미리보기라 아무것도 쓰지 않았습니다. --execute 로 실행하면 반영합니다.")
    return summary


# ============================================================
# CLI
# ============================================================

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="다른 장비에서 수집한 tweet_scrapper_history 결과(state/ 와 일자 폴더)를 작업 폴더에 합칩니다.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=("사용 예:\n"
                "  미리보기 (아무것도 쓰지 않고 할 일만 로그):\n"
                "    --source data/tweet_history_import_20261212 --usernames kakashiii111,mems6934\n"
                "  반영:\n"
                "    --source data/tweet_history_import_20261212 --usernames kakashiii111,mems6934 --execute\n"
                "합친 뒤 같은 범위를 tweet_scrapper_history --execute 로 실행하면 ok 건은 검색 없이 GCS 에 올립니다.\n"
                "충돌·오류가 있으면 종료 코드 1 입니다. (충돌·건너뜀이 아닌 일자는 반영)"))
    parser.add_argument("--source", required=True,
                        help="가져올 tweet_history 폴더 (state/ 와 {yyyymmdd}/ 가 있는 폴더)")
    parser.add_argument("--target", default=None,
                        help=f"합칠 작업 폴더 (기본값: {hist.WORK_DIR})")
    parser.add_argument("--usernames", default=None,
                        help="쉼표로 구분한 유저 아이디 (예: a,b). 없으면 source state/ 의 모든 유저")
    parser.add_argument("--execute", action="store_true",
                        help="target 에 씀. 없으면 아무것도 쓰지 않고 할 일만 로그로 남기는 미리보기")
    return parser


def validate_args(parser: argparse.ArgumentParser, args) -> tuple:
    """
    인자를 검증하고 (source 폴더, target 폴더, 유저 목록, source state/ 에서 무시한 파일 목록)을 돌려줍니다.
    오류면 parser.error 로 끝냅니다(SystemExit).
    --usernames 가 없으면 source state/ 의 유저 상태 파일로 유저를 정합니다. 아무것도 쓰지 않습니다.
    """
    source = os.path.abspath(args.source)
    target = os.path.abspath(args.target or hist.WORK_DIR)
    if not os.path.isdir(source):
        parser.error(f"--source 폴더가 없습니다: {source}")
    if not os.path.isdir(os.path.join(source, hist.STATE_DIR_NAME)):
        parser.error(f"--source 에 {hist.STATE_DIR_NAME}/ 폴더가 없습니다: {source}")
    if os.path.exists(target) and not os.path.isdir(target):
        parser.error(f"--target 이 폴더가 아닙니다: {target}")
    if os.path.realpath(source) == os.path.realpath(target) or \
            (os.path.exists(target) and os.path.samefile(source, target)):
        parser.error(f"--source 와 --target 이 같은 폴더입니다: {source}")

    ignored = []
    if args.usernames is not None:
        try:
            users = hist.parse_usernames(args.usernames)
        except ValueError as e:
            parser.error(str(e))
    else:
        users, ignored = discover_users(source)
        if not users:
            parser.error(f"--source 의 {hist.STATE_DIR_NAME}/ 에 유저 상태 파일({{user}}.json)이 없습니다: {source}")
    return source, target, users, ignored


def main(argv=None, now=None) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
        source, target, users, ignored = validate_args(parser, args)
    except SystemExit as e:
        # --help 는 0, 인자 오류는 argparse 기본값(2) 대신 1 로 끝낸다
        return 0 if e.code in (0, None) else 1

    logger.info("==== tweet_history_import ====")
    logger.info(f"args => {vars(args)}")
    logger.info(f"source: {source}")
    logger.info(f"target: {target}")
    if args.usernames is None:
        logger.info(f"--usernames 가 없어 source {hist.STATE_DIR_NAME}/ 의 유저 상태 파일로 정합니다.")
        if ignored:
            logger.info(f"source {hist.STATE_DIR_NAME}/ 에서 유저 상태 파일이 아니라 무시한 파일 {len(ignored)}개: {ignored}")
    logger.info(f"대상 유저 {len(users)}명: {users}")

    try:
        if not args.execute:
            if not os.path.isdir(target):
                logger.info(f"target 폴더가 없습니다. --execute 로 실행하면 만듭니다: {target}")
            return run_import(users, source, target, execute=False, now=now).exit_code

        os.makedirs(target, exist_ok=True)
        lock = acquire_lock(target)
        if lock is None:
            logger.error(f"이미 실행 중입니다. (다른 실행이 {os.path.join(target, LOCK_FILE_NAME)} 을 잠그고 있음. "
                         "tweet_scrapper_history 배치가 끝난 뒤 다시 실행하세요)")
            return 1
        try:
            return run_import(users, source, target, execute=True, now=now).exit_code
        finally:
            lock.close()

    except Exception:
        logger.error("스크립트 실행 중 처리되지 않은 예외 발생", exc_info=True)
        return 1


if __name__ == "__main__":
    sys.exit(main())
