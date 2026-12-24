"""
/execute-batch 요청 본문을 batch_type 별로 검증하는 Pydantic 모델 모음

요청 모델은 두 갈래다.
  - 엄격한 3종 (news, tweet, tweet_2nd): 응답 전에 동기로 실행하도록 바꾸는 배치. 받는 인자가 없으며,
    정의하지 않은 키가 있으면 거절한다 (키 오타나 스케줄러에 남은 예전 본문이 조용히 지나가지 않게)
  - 느슨한 3종 (tweet_rerun, tweet_single_user, tweet_daily_dup): 지금 동작을 그대로 두는 배치 (BACKGROUND_BATCH_TYPES).
    모르는 최상위 키는 무시하고, params 는 dict 이면 내용을 보지 않는다

스케줄러 요청 본문을 이 모듈만으로 확인할 수 있도록 표준 라이브러리와 pydantic 만 import 한다.
"""
from typing import Annotated, Literal, Union

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

# 응답 뒤 백그라운드로 도는 배치 종류
BACKGROUND_BATCH_TYPES = ("tweet_rerun", "tweet_single_user", "tweet_daily_dup")


class StrictModel(BaseModel):
    """정의하지 않은 키를 거절하는 모델"""
    model_config = ConfigDict(extra="forbid")


class NoParams(StrictModel):
    """받는 인자가 없는 배치의 params (빈 객체만 허용)"""


class NewsBatchRequest(StrictModel):
    batch_type: Literal["news"]
    params: NoParams = Field(default_factory=NoParams)


class TweetBatchRequest(StrictModel):
    batch_type: Literal["tweet"]
    params: NoParams = Field(default_factory=NoParams)


class Tweet2ndBatchRequest(StrictModel):
    batch_type: Literal["tweet_2nd"]
    params: NoParams = Field(default_factory=NoParams)


class TweetRerunBatchRequest(BaseModel):
    batch_type: Literal["tweet_rerun"]
    params: dict = Field(default_factory=dict)


class TweetSingleUserBatchRequest(BaseModel):
    batch_type: Literal["tweet_single_user"]
    params: dict = Field(default_factory=dict)


class TweetDailyDupBatchRequest(BaseModel):
    batch_type: Literal["tweet_daily_dup"]
    params: dict = Field(default_factory=dict)


# batch_type 값으로 요청 모델을 고른다
BatchRequest = Annotated[
    Union[
        NewsBatchRequest,
        TweetBatchRequest,
        Tweet2ndBatchRequest,
        TweetRerunBatchRequest,
        TweetSingleUserBatchRequest,
        TweetDailyDupBatchRequest,
    ],
    Field(discriminator="batch_type"),
]

batch_request_adapter = TypeAdapter(BatchRequest)
