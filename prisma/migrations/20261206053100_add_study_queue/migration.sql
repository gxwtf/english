ALTER TABLE "User" ADD COLUMN "studyQueueSettings" JSONB;
ALTER TABLE "QuestionQueue" ADD COLUMN "studyQueue" JSONB;

CREATE TABLE "StudyQueue" (
    "userId" INTEGER NOT NULL,
    "scope" TEXT NOT NULL,
    "entries" JSONB NOT NULL,
    "avoidWordIds" INTEGER[] NOT NULL DEFAULT ARRAY[]::INTEGER[],
    "graduated" INTEGER NOT NULL DEFAULT 0,
    CONSTRAINT "StudyQueue_pkey" PRIMARY KEY ("userId", "scope"),
    CONSTRAINT "StudyQueue_userId_fkey" FOREIGN KEY ("userId") REFERENCES "User"("userId") ON DELETE CASCADE ON UPDATE CASCADE
);
