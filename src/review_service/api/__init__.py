from fastapi import APIRouter

from review_service.api import admin, health, ratings, reviews

router = APIRouter()
for module in (reviews, ratings, admin, health):
    router.include_router(module.router)
