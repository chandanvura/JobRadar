import test from 'node:test';
import assert from 'node:assert/strict';
import fixtures from '../../config/experience-fixtures.json' with {type:'json'};
import {analyzeExperience,experienceWithinPolicy,experienceDecision} from '../lib/job-experience.ts';
import {normalizeExperience} from '../lib/job-requirements.ts';
import {matchesCareerView} from '../lib/job-view.ts';
for(const fixture of fixtures)test(`experience: ${fixture.name}`,()=>{
 const result=analyzeExperience(fixture.text);
 assert.deepEqual([result.min,result.max,result.status],[fixture.min,fixture.max,fixture.status]);
 if('preferred' in fixture)assert.equal(result.preferred.length,fixture.preferred);
 assert.ok([...result.required,...result.preferred].every(item=>item.evidence&&item.section));
 const expected=fixture.status!=='stated'?'Verify JD before shortlisting':experienceWithinPolicy(fixture.min,fixture.max)?'Shortlist by experience':'Do not shortlist by experience';
 assert.equal(experienceDecision(result),expected);
 const normalized=normalizeExperience(job({description:fixture.text,experience_min:fixture.min,experience_max:fixture.max,experience_label:result.label}));
 assert.equal(matchesCareerView(normalized,'Recommended',0,3,true),expected==='Shortlist by experience');
});
test('old numeric scan values cannot approve missing, unsupported or negated JD evidence',()=>{
 for(const description of [undefined,'','Build APIs using Java.','Experience: 2 years of Java is not required']){
  const result=normalizeExperience(job({experience_min:1,experience_max:2,experience_label:'1–2',description}));
  assert.equal(result.is_eligible,0);assert.equal(result.experience_min,null);assert.equal(result.experience_max,null);
  assert.equal(matchesCareerView(result,'Recommended',0,3,true),false);
 }
});
const job=(changes={})=>({title:'Java Developer',is_active:1,is_eligible:1,experience_min:null,experience_max:null,experience_label:'Unknown',eligibility_reason:'Experience not stated — verify',...changes});
test('invalid historical scan range displays JD evidence without granting eligibility',()=>{
 const result=normalizeExperience(job({experience_min:5,experience_max:3,experience_label:'5–3',description:'Required qualifications: 1.5–3 years of experience in consulting.'}));
 assert.deepEqual([result.experience_min,result.experience_max,result.experience_label],[1.5,3,'1.5–3']);
 assert.equal(result.is_eligible,0);
 assert.match(result.eligibility_reason,/Invalid scan experience/);
 assert.equal(matchesCareerView(result,'Recommended',0,3,true),false);
});
test('JD extraction repairs labels without fabricating scan approval or weakening stricter scan evidence',()=>{
 const result=normalizeExperience(job({is_eligible:0,description:'Experience: 1–2 years'}));
 assert.equal(result.experience_min,1);assert.equal(result.is_eligible,0);assert.match(result.eligibility_reason,/awaiting scan verification/);
 const stricter=normalizeExperience(job({experience_min:5,experience_max:8,experience_label:'5–8',description:'Experience: 1–2 years'}));
 assert.equal(stricter.experience_min,5);assert.equal(stricter.is_eligible,0);assert.match(stricter.eligibility_reason,/differs/);
 for(const description of ["Qualifications: Bachelor's with 4 years experience or Master's with 2 years experience",'Experience: 3–1 years','Preferred Experience: 2 years'])assert.equal(normalizeExperience(job({description})).is_eligible,0);
});
test('verified recommendations reject unknown but include stated open 2+ requirements',()=>{
 assert.equal(matchesCareerView(job(),'Recommended',0,2,true),false);
 assert.equal(matchesCareerView(job({experience_min:2}),'Recommended',0,2,true),true);
 assert.equal(experienceWithinPolicy(2,null),true);assert.equal(experienceWithinPolicy(1,3),true);
 assert.equal(experienceWithinPolicy(3,null),true);
 assert.equal(experienceWithinPolicy(4,null),false);
});

test('full experience sentences survive long clauses and explanations separate required from preferred',async()=>{
 const {experienceExplanation}=await import('../lib/job-experience.ts');
 const sentence='Candidate must have 1–3 years of professional experience '+('working with Java and AWS systems '.repeat(18)).trim()+'.';
 const result=analyzeExperience(sentence);
 assert.equal(result.required[0].evidence,sentence);assert.ok(result.required[0].evidence.length>400);
 assert.match(experienceExplanation(result),/meets the portal experience rule/);
 assert.match(experienceExplanation(analyzeExperience('Preferred experience: 2 years')),/Only preferred/);
});

test('minimum-based policy admits broad ranges through two years and rejects invalid evidence',()=>{
 for(const min of [0,1,1.5,2])for(const max of [5,10,null]) {
  assert.equal(experienceWithinPolicy(min,max),true);
  assert.equal(matchesCareerView(job({experience_min:min,experience_max:max}),'Recommended',0,2,true),true);
 }
 for(const [min,max] of [[null,null],[-1,3],[3,2],[3.5,5],[4,null]])assert.equal(experienceWithinPolicy(min,max),false);
 assert.equal(matchesCareerView(job({experience_min:3,experience_max:5}),'Recommended',0,3,true),true);
 assert.equal(matchesCareerView(job({experience_min:4,experience_max:6}),'Recommended',0,3,true),false);
});
