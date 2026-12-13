-- D-089: no uploaded company stops for want of an offer. With no evidenced pain point and no automation in the sheet,
-- the company gets a general offer: an automation that fits its kind of business, asked as a question.
ALTER TABLE engine_opportunities DROP CONSTRAINT IF EXISTS engine_opportunities_sheet_offer_check;
ALTER TABLE engine_opportunities ADD CONSTRAINT engine_opportunities_sheet_offer_check
    CHECK (sheet_offer IN ('pain_point','automation','general'));
