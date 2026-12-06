import type { QuestionType } from './word';
import type {
  FillBlankOptions, TranslateOptions, MeaningSelectOptions, DefinitionFillBlankOptions,
  WordSelectTranslateOptions, WordCardOptions,
} from './problem';

export interface StudyPracticeSource {
  bookIds?: number[] | null;
  wordIds?: number[];
  sourceQuestionId?: string;
}

export interface StudyPracticeRequest {
  type: QuestionType;
  fillBlank?: FillBlankOptions;
  translate?: TranslateOptions;
  meaningSelect?: MeaningSelectOptions;
  meaningSelectEn?: MeaningSelectOptions;
  definitionFillBlank?: DefinitionFillBlankOptions;
  wordSelectTranslate?: WordSelectTranslateOptions;
  wordCard?: WordCardOptions;
  deepThinking?: boolean;
  includeRelatedWords?: boolean;
  allowFormChange?: boolean;
  useSpacedRepetition?: boolean;
}
