from fastapi import APIRouter

from review_service.api import health, ratings, reviews

router = APIRouter()
for module in (reviews, ratings, health):
    router.include_router(module.router)
