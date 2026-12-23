#!/bin/bash

# generate_config.sh 실행
# echo "Executing generate_config.sh..."
# . $PWD/scripts/generate_config.sh

# tweet post scrapping 실행
echo "Executing tweet_scrapper_post.py"
python3 $PWD/src/services/tweet_scrapper_post.py
exit_code=$?

# 수집이 중단되면 시도하지 않은 계정의 예전 수집 파일이 data/ 에 남으므로 요약·메일 발송을 하지 않는다
if [ $exit_code -ne 0 ]; then
  echo "ERROR: tweet_scrapper_post.py failed. (exit code: $exit_code) 요약과 메일 발송을 하지 않고 끝냅니다."
  exit $exit_code
fi

echo "tweet_scrapper_post.py completed."

# tweet summary 실행
echo "Executing tweet_summarizer.py"
python3 $PWD/src/services/tweet_summarizer.py
exit_code=$?

# 요약이 실패하면 예전 실행의 summarized_posts.json 이 메일로 나갈 수 있으므로 메일 발송을 하지 않는다
if [ $exit_code -ne 0 ]; then
  echo "ERROR: tweet_summarizer.py failed. (exit code: $exit_code) 메일 발송을 하지 않고 끝냅니다."
  exit $exit_code
fi

echo "tweet_summarizer.py completed."

# send result of summary
python3 $PWD/src/services/send_mail_tweet.py $NVR_MAIL_PWD

echo "send_mail_tweet.py completed.!"