token= glpat-xffyH64lTMVs2Hh-J2pvbm86MQp1OmdtYzMxCw.01.120othj7z
run
python3 gitlab_project_review_loc.py \
 --host https://gitlab.com \
 --token "<TOKEN_LU>" \
 --project-path black_owl/tablelink-backend \
 --state merged \
 --since 2025-05-01 \
 --until 2025-08-13 \
 --workers 24 \
 --no-approvals \
