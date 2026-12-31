import React, { useEffect, useState } from 'react';
import {
  FileCheck,
  Upload,
  CheckCircle2,
  AlertCircle,
  Download,
  Ban,
  RefreshCw,
  Eye,
  X,
  Send,
  PenTool,
  Sparkles,
} from 'lucide-react';
import { api } from '../api';

const FALLBACK_LETTER_TYPES = [
  { code: 'OFFER_LETTER', label: '1. Employee Offer Letter' },
  { code: 'INTERNSHIP_OFFER_LETTER', label: '2. Internship Offer Letter' },
  { code: 'APPOINTMENT_LETTER', label: '3. Appointment Letter' },
  { code: 'EMPLOYMENT_AGREEMENT', label: '4. Employment Agreement' },
  { code: 'PROBATION_LETTER', label: '5. Probation Period Letter' },
  { code: 'CONFIRMATION_LETTER', label: '6. Employment Confirmation Letter' },
  { code: 'PROMOTION_LETTER', label: '7. Promotion Letter' },
  { code: 'SALARY_REVISION_LETTER', label: '8. Salary Revision Letter' },
  { code: 'EXPERIENCE_LETTER', label: '9. Experience Letter' },
  { code: 'RELIEVING_LETTER', label: '10. Relieving Letter' },
  { code: 'LOR', label: '11. Letter of Recommendation (LOR)' },
  { code: 'INTERNSHIP_COMPLETION_CERTIFICATE', label: '12. Internship Completion Certificate' },
  { code: 'INTERNSHIP_EXPERIENCE_LETTER', label: '13. Internship Experience Letter' },
];

const FALLBACK_TEMPLATE_TYPES = [
  { code: 'COMPANY_LETTERHEAD', label: 'Universal Company Letterhead (All Letters)' },
  ...FALLBACK_LETTER_TYPES,
];

export const LettersSection: React.FC = () => {
  const [tab, setTab] = useState<'templates' | 'letters'>('letters');
  const [templates, setTemplates] = useState<any[]>([]);
  const [letters, setLetters] = useState<any[]>([]);
  const [employees, setEmployees] = useState<any[]>([]);
  const [candidates, setCandidates] = useState<any[]>([]);
  const [signatures, setSignatures] = useState<any[]>([]);
  const [letterTypes, setLetterTypes] = useState(FALLBACK_LETTER_TYPES);
  const [templateTypes, setTemplateTypes] = useState(FALLBACK_TEMPLATE_TYPES);
  const [loading, setLoading] = useState(true);
  const [notice, setNotice] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  // Template upload form
  const [tplName, setTplName] = useState('');
  const [tplType, setTplType] = useState('COMPANY_LETTERHEAD');
  const [tplAudience, setTplAudience] = useState('BOTH');
  const [tplActivate, setTplActivate] = useState(true);
  const [tplFile, setTplFile] = useState<File | null>(null);

  // Authority Signature upload form
  const [sigName, setSigName] = useState('');
  const [sigDesig, setSigDesig] = useState('');
  const [sigFile, setSigFile] = useState<File | null>(null);

  // Unified 13-Letter Generator state
  const [selectedDocType, setSelectedDocType] = useState('OFFER_LETTER');
  const [targetKind, setTargetKind] = useState<'EMPLOYEE' | 'CANDIDATE'>('EMPLOYEE');
  const [selectedEmpId, setSelectedEmpId] = useState('');
  const [selectedCandId, setSelectedCandId] = useState('');
  const [selectedSigId, setSelectedSigId] = useState('');
  const [prefillFields, setPrefillFields] = useState<{ key: string; label: string; value: string; auto_filled: boolean }[]>([]);
  const [fieldValues, setFieldValues] = useState<Record<string, string>>({});
  const [loadingPrefill, setLoadingPrefill] = useState(false);
  const [creatingDraft, setCreatingDraft] = useState(false);

  // Preview & Issue Modal state
  const [previewData, setPreviewData] = useState<any | null>(null);
  const [loadingPreview, setLoadingPreview] = useState(false);
  const [issuingId, setIssuingId] = useState<number | null>(null);
  const [tplPreviewData, setTplPreviewData] = useState<any | null>(null);
  const [loadingTplPreview, setLoadingTplPreview] = useState(false);

  const loadAll = async () => {
    try {
      setLoading(true);
      const [tList, lList, eList, cList, sList, cat] = await Promise.all([
        api.getDocumentTemplates().catch(() => []),
        api.getGeneratedLetters().catch(() => []),
        api.getEmployees().catch(() => []),
        api.getCandidates().catch(() => []),
        api.getAuthoritySignatures().catch(() => []),
        api.getLetterCatalog().catch(() => null),
      ]);
      setTemplates(tList);
      setLetters(lList);
      setEmployees(eList);
      setCandidates(cList);
      setSignatures(sList);
      if (sList.length > 0 && !selectedSigId) {
        setSelectedSigId(sList[0].id);
      }
      if (cat?.letter_types?.length) setLetterTypes(cat.letter_types);
      if (cat?.template_types?.length) setTemplateTypes(cat.template_types);
    } catch (err: any) {
      setError(err.message || 'Failed to load letters & templates');
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    loadAll();
  }, []);

  // Auto-extract employee/candidate profile details whenever letter type or recipient changes
  useEffect(() => {
    const hasTarget = (targetKind === 'EMPLOYEE' && selectedEmpId) || (targetKind === 'CANDIDATE' && selectedCandId);
    if (!hasTarget) {
      setPrefillFields([]);
      setFieldValues({});
      return;
    }
    let cancelled = false;
    setLoadingPrefill(true);
    api
      .prefillLetterFields(
        selectedDocType,
        targetKind === 'EMPLOYEE' ? selectedEmpId : undefined,
        targetKind === 'CANDIDATE' ? Number(selectedCandId) : undefined
      )
      .then((res) => {
        if (cancelled) return;
        setPrefillFields(res.fields || []);
        const map: Record<string, string> = {};
        for (const f of res.fields || []) {
          map[f.key] = f.value || '';
        }
        // Apply selected authority signature name/designation if present
        const chosenSig = signatures.find((s) => s.id === selectedSigId);
        if (chosenSig) {
          if (!map.authorized_signatory_name) map.authorized_signatory_name = chosenSig.signatory_name;
          if (!map.authorized_signatory_designation) map.authorized_signatory_designation = chosenSig.signatory_designation;
          if (!map.signatory_name) map.signatory_name = chosenSig.signatory_name;
          if (!map.signatory_designation) map.signatory_designation = chosenSig.signatory_designation;
        }
        setFieldValues(map);
      })
      .catch((err: any) => {
        if (!cancelled) setError(err.message || 'Failed to auto-fill employee fields');
      })
      .finally(() => {
        if (!cancelled) setLoadingPrefill(false);
      });
    return () => {
      cancelled = true;
    };
  }, [selectedDocType, targetKind, selectedEmpId, selectedCandId]);

  const handleUploadTemplate = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!tplFile || !tplName.trim()) return;
    try {
      setError(null);
      setNotice(null);
      const fd = new FormData();
      fd.append('name', tplName.trim());
      fd.append('document_type', tplType);
      fd.append('target_audience', tplAudience);
      fd.append('activate_immediately', String(tplActivate));
      fd.append('file', tplFile);
      await api.uploadDocumentTemplate(fd);
      setTplName('');
      setTplFile(null);
      setNotice('Official Word letterhead (.docx) uploaded and validated successfully.');
      await loadAll();
    } catch (err: any) {
      setError(err.message || 'Failed to upload template');
    }
  };

  const handleUploadSignature = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!sigFile || !sigName.trim() || !sigDesig.trim()) return;
    try {
      setError(null);
      setNotice(null);
      const fd = new FormData();
      fd.append('signatory_name', sigName.trim());
      fd.append('signatory_designation', sigDesig.trim());
      fd.append('file', sigFile);
      const created = await api.uploadAuthoritySignature(fd);
      setSigName('');
      setSigDesig('');
      setSigFile(null);
      setSelectedSigId(created.id);
      setNotice(`Authority signature for ${created.signatory_name} uploaded successfully.`);
      await loadAll();
    } catch (err: any) {
      setError(err.message || 'Failed to upload authority signature');
    }
  };

  const handleCreateDraft = async (e: React.FormEvent) => {
    e.preventDefault();
    try {
      setCreatingDraft(true);
      setError(null);
      setNotice(null);
      const created = await api.generateUnifiedLetterDraft({
        document_type: selectedDocType,
        employee_id: targetKind === 'EMPLOYEE' ? selectedEmpId : undefined,
        candidate_id: targetKind === 'CANDIDATE' ? Number(selectedCandId) : undefined,
        signature_id: selectedSigId || undefined,
        fields: fieldValues,
      });
      setNotice(`Draft ${created.document_number} created! Click "View Draft" below to review before approving & sending.`);
      await loadAll();
      // Immediately open preview so HR can review right away
      await handleOpenPreview(created.id);
    } catch (err: any) {
      setError(err.message || 'Failed to generate letter draft');
    } finally {
      setCreatingDraft(false);
    }
  };

  const handleOpenPreview = async (letterId: number) => {
    try {
      setLoadingPreview(true);
      setError(null);
      const data = await api.previewHrLetter(letterId);
      setPreviewData(data);
    } catch (err: any) {
      setError(err.message || 'Failed to load letter preview');
    } finally {
      setLoadingPreview(false);
    }
  };

  const handleApproveAndSend = async (letter: any) => {
    try {
      setIssuingId(letter.id);
      setError(null);
      setNotice(null);
      await api.approveAndIssueLetter(letter.id, { authorized_signatory: letter.authorized_signatory });
      setNotice(`Letter ${letter.document_number} approved, issued in Word format, and delivered to employee profile.`);
      setPreviewData(null);
      await loadAll();
    } catch (err: any) {
      setError(err.message || 'Failed to approve & issue letter');
    } finally {
      setIssuingId(null);
    }
  };

  const autoFilledFields = prefillFields.filter((f) => f.auto_filled);
  const missingFields = prefillFields.filter((f) => !f.auto_filled);

  return (
    <div className="space-y-6">
      <div className="glass-panel rounded-2xl p-4 flex flex-col sm:flex-row items-start sm:items-center justify-between gap-3 border border-white/80">
        <div>
          <h2 className="text-lg font-bold text-[#16194F] flex items-center gap-2">
            <FileCheck className="w-5 h-5 text-[#00A3E0]" />
            <span>Official Letters, Word Letterheads &amp; Signatures</span>
          </h2>
          <p className="text-xs text-slate-500">
            Generate all 13 official letters on your Word letterhead (.docx) with profile auto-fill, missing-field entry, authority signature image, and draft review.
          </p>
        </div>
        <div className="flex items-center gap-1 bg-white/70 p-1 rounded-xl border border-slate-200 text-xs font-bold">
          <button
            type="button"
            onClick={() => setTab('letters')}
            className={`cursor-pointer px-3 py-1.5 rounded-lg ${
              tab === 'letters' ? 'bg-[#16194F] text-white' : 'text-slate-600 hover:bg-slate-100'
            }`}
          >
            Generate &amp; Issue Letters ({letters.length})
          </button>
          <button
            type="button"
            onClick={() => setTab('templates')}
            className={`cursor-pointer px-3 py-1.5 rounded-lg ${
              tab === 'templates' ? 'bg-[#16194F] text-white' : 'text-slate-600 hover:bg-slate-100'
            }`}
          >
            Word Letterheads ({templates.length}) &amp; Signatures ({signatures.length})
          </button>
        </div>
      </div>

      {notice && (
        <div className="p-3 rounded-xl bg-emerald-50 text-emerald-800 text-xs border border-emerald-200 flex items-center gap-2">
          <CheckCircle2 className="w-4 h-4 shrink-0 text-emerald-600" />
          <span>{notice}</span>
        </div>
      )}
      {error && (
        <div className="p-3 rounded-xl bg-red-50 text-red-700 text-xs border border-red-200 flex items-center gap-2">
          <AlertCircle className="w-4 h-4 shrink-0 text-red-600" />
          <span>{error}</span>
        </div>
      )}

      {loading ? (
        <div className="py-12 text-center text-slate-400 text-xs">Loading templates, signatures &amp; letters...</div>
      ) : tab === 'templates' ? (
        <div className="space-y-6">
          <div className="grid grid-cols-1 lg:grid-cols-2 gap-6">
            {/* Upload Company Word Letterhead (.docx) */}
            <div className="glass-panel rounded-2xl p-5 border border-white/80">
              <h3 className="text-sm font-bold text-[#16194F] mb-2 flex items-center gap-2">
                <Upload className="w-4 h-4 text-[#00A3E0]" />
                <span>Upload Company Word Letterhead (.docx)</span>
              </h3>
              <p className="text-[11px] text-slate-500 mb-3">
                Upload your blank official company letterhead once as <strong>Universal Company Letterhead</strong> to automatically generate all 13 letter types on it, or upload a custom .docx for a specific letter type.
              </p>
              <form onSubmit={handleUploadTemplate} className="space-y-3">
                <input
                  type="text"
                  required
                  value={tplName}
                  onChange={(e) => setTplName(e.target.value)}
                  placeholder="Template Name (e.g., Expandit Official Letterhead 2026)"
                  className="glass-input w-full px-3 py-2 rounded-xl text-xs"
                />
                <select
                  value={tplType}
                  onChange={(e) => setTplType(e.target.value)}
                  className="glass-input w-full px-3 py-2 rounded-xl text-xs font-semibold text-[#16194F]"
                >
                  {templateTypes.map((t) => (
                    <option key={t.code} value={t.code}>{t.label}</option>
                  ))}
                </select>
                <select
                  value={tplAudience}
                  onChange={(e) => setTplAudience(e.target.value)}
                  className="glass-input w-full px-3 py-2 rounded-xl text-xs font-semibold"
                >
                  <option value="BOTH">Both Employee &amp; Intern</option>
                  <option value="EMPLOYEE">Employee Only</option>
                  <option value="INTERN">Intern Only</option>
                </select>
                <input
                  type="file"
                  required
                  accept=".docx"
                  onChange={(e) => setTplFile(e.target.files?.[0] || null)}
                  className="text-xs"
                />
                <label className="flex items-center gap-2 text-xs text-slate-600">
                  <input
                    type="checkbox"
                    checked={tplActivate}
                    onChange={(e) => setTplActivate(e.target.checked)}
                  />
                  <span>Activate this letterhead immediately</span>
                </label>
                <button type="submit" className="cursor-pointer w-full py-2 rounded-xl text-xs font-bold bg-[#16194F] text-white">
                  Upload Word Letterhead (.docx)
                </button>
              </form>
            </div>

            {/* Upload Authority Signature (PNG/JPG) */}
            <div className="glass-panel rounded-2xl p-5 border border-white/80">
              <h3 className="text-sm font-bold text-[#16194F] mb-2 flex items-center gap-2">
                <PenTool className="w-4 h-4 text-emerald-600" />
                <span>Upload Authority Signature (PNG / JPG)</span>
              </h3>
              <p className="text-[11px] text-slate-500 mb-3">
                Upload a transparent PNG or clean JPG signature of your Authorized Signatory. It will be embedded automatically into the signature block of generated Word letters.
              </p>
              <form onSubmit={handleUploadSignature} className="space-y-3">
                <input
                  type="text"
                  required
                  value={sigName}
                  onChange={(e) => setSigName(e.target.value)}
                  placeholder="Signatory Full Name (e.g., Ankit Raj)"
                  className="glass-input w-full px-3 py-2 rounded-xl text-xs"
                />
                <input
                  type="text"
                  required
                  value={sigDesig}
                  onChange={(e) => setSigDesig(e.target.value)}
                  placeholder="Signatory Designation (e.g., Director / Head of HR)"
                  className="glass-input w-full px-3 py-2 rounded-xl text-xs"
                />
                <input
                  type="file"
                  required
                  accept=".png,.jpg,.jpeg"
                  onChange={(e) => setSigFile(e.target.files?.[0] || null)}
                  className="text-xs"
                />
                <button type="submit" className="cursor-pointer w-full py-2 rounded-xl text-xs font-bold bg-emerald-600 hover:bg-emerald-700 text-white">
                  Upload Authority Signature
                </button>
              </form>

              {signatures.length > 0 && (
                <div className="mt-4 pt-3 border-t border-slate-200 space-y-1.5">
                  <div className="text-[11px] font-bold text-slate-500 uppercase">Saved Authority Signatures</div>
                  {signatures.map((s) => (
                    <div key={s.id} className="p-2 rounded-xl bg-white/75 border border-slate-200 flex items-center justify-between text-xs">
                      <div>
                        <span className="font-bold text-[#16194F]">{s.signatory_name}</span>{' '}
                        <span className="text-[11px] text-slate-500">({s.signatory_designation})</span>
                      </div>
                      <span className="text-[10px] font-mono text-slate-400">{s.original_filename}</span>
                    </div>
                  ))}
                </div>
              )}
            </div>
          </div>

          {/* Uploaded Templates List */}
          <div className="glass-panel rounded-2xl p-5 border border-white/80">
            <h3 className="text-sm font-bold text-[#16194F] mb-3">Uploaded Word Letterhead Versions</h3>
            {templates.length === 0 ? (
              <p className="text-xs text-slate-400 italic py-4 text-center">No .docx letterhead templates uploaded yet.</p>
            ) : (
              <div className="space-y-2">
                {templates.map((t) => (
                  <div key={t.id} className="p-3 rounded-xl bg-white/75 border border-slate-200 flex items-center justify-between text-xs">
                    <div>
                      <div className="font-bold text-[#16194F]">
                        {t.name} <span className="font-mono text-[10px] text-slate-500">v{t.version}</span>
                      </div>
                      <div className="text-[10px] text-slate-500">
                        {t.document_type} · {t.target_audience} · {t.original_filename}
                      </div>
                    </div>
                    <div className="flex items-center gap-2 shrink-0">
                      <button
                        type="button"
                        disabled={loadingTplPreview}
                        onClick={async () => {
                          try {
                            setError(null);
                            setLoadingTplPreview(true);
                            const res = await api.previewDocumentTemplate(t.id);
                            setTplPreviewData(res);
                          } catch (err: any) {
                            setError(err.message || 'Failed to load template preview');
                          } finally {
                            setLoadingTplPreview(false);
                          }
                        }}
                        className="cursor-pointer inline-flex items-center gap-1 px-2.5 py-1 rounded-lg bg-indigo-50 hover:bg-indigo-100 border border-indigo-200 text-[11px] font-bold text-indigo-800"
                      >
                        <Eye className="w-3 h-3" />
                        <span>View</span>
                      </button>
                      {t.is_active ? (
                        <span className="px-2.5 py-1 rounded-full bg-emerald-100 text-emerald-800 text-[10px] font-bold">Active</span>
                      ) : (
                        <button
                          type="button"
                          onClick={async () => {
                            try {
                              setError(null);
                              await api.activateDocumentTemplate(t.id);
                              await loadAll();
                            } catch (err: any) {
                              setError(err.message || 'Failed to activate template');
                            }
                          }}
                          className="cursor-pointer px-2.5 py-1 rounded-lg bg-slate-100 hover:bg-slate-200 text-[11px] font-bold text-slate-700"
                        >
                          Activate
                        </button>
                      )}
                      <button
                        type="button"
                        onClick={async () => {
                          if (!window.confirm(`Remove template "${t.name}" (v${t.version})?`)) return;
                          try {
                            setError(null);
                            const res = await api.deleteDocumentTemplate(t.id);
                            setNotice(res.message || 'Template removed.');
                            await loadAll();
                          } catch (err: any) {
                            setError(err.message || 'Failed to remove template');
                          }
                        }}
                        className="cursor-pointer px-2.5 py-1 rounded-lg bg-red-50 hover:bg-red-100 border border-red-200 text-[11px] font-bold text-red-700"
                      >
                        Remove
                      </button>
                    </div>
                  </div>
                ))}
              </div>
            )}
          </div>
        </div>
      ) : (
        <div className="space-y-6">
          {/* Unified 13-Letter Generator with Auto-Fill + Missing Fields */}
          <div className="glass-panel rounded-2xl p-5 border border-white/80 space-y-4">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <h3 className="text-sm font-bold text-[#16194F] flex items-center gap-2">
                <Sparkles className="w-4 h-4 text-[#00A3E0]" />
                <span>Generate Official Letter Draft (All 13 Formats)</span>
              </h3>
              {templates.length === 0 && (
                <button
                  type="button"
                  onClick={() => setTab('templates')}
                  className="cursor-pointer text-[11px] font-bold text-amber-700 bg-amber-50 border border-amber-200 px-2.5 py-1 rounded-lg"
                >
                  Upload Word Letterhead First →
                </button>
              )}
            </div>

            <form onSubmit={handleCreateDraft} className="space-y-4">
              <div className="grid grid-cols-1 sm:grid-cols-4 gap-3">
                <div className="sm:col-span-2">
                  <label className="text-[11px] font-bold text-slate-600 block mb-1">1. Select Letter Type</label>
                  <select
                    value={selectedDocType}
                    onChange={(e) => setSelectedDocType(e.target.value)}
                    className="glass-input w-full px-3 py-2 rounded-xl text-xs font-bold text-[#16194F]"
                  >
                    {letterTypes.map((lt) => (
                      <option key={lt.code} value={lt.code}>{lt.label}</option>
                    ))}
                  </select>
                </div>

                <div>
                  <label className="text-[11px] font-bold text-slate-600 block mb-1">2. Recipient</label>
                  <div className="flex gap-1.5">
                    <select
                      value={targetKind}
                      onChange={(e) => setTargetKind(e.target.value as 'EMPLOYEE' | 'CANDIDATE')}
                      className="glass-input px-2 py-2 rounded-xl text-xs font-semibold w-28"
                    >
                      <option value="EMPLOYEE">Employee</option>
                      <option value="CANDIDATE">Candidate</option>
                    </select>
                    {targetKind === 'EMPLOYEE' ? (
                      <select
                        required
                        value={selectedEmpId}
                        onChange={(e) => setSelectedEmpId(e.target.value)}
                        className="glass-input flex-1 px-2 py-2 rounded-xl text-xs"
                      >
                        <option value="">Select Employee...</option>
                        {employees.map((e) => (
                          <option key={e.employee_id} value={e.employee_id}>
                            {e.employee_id} — {e.name}
                          </option>
                        ))}
                      </select>
                    ) : (
                      <select
                        required
                        value={selectedCandId}
                        onChange={(e) => setSelectedCandId(e.target.value)}
                        className="glass-input flex-1 px-2 py-2 rounded-xl text-xs"
                      >
                        <option value="">Select Candidate...</option>
                        {candidates.map((c) => (
                          <option key={c.id} value={c.id}>
                            {c.full_name} ({c.candidate_type})
                          </option>
                        ))}
                      </select>
                    )}
                  </div>
                </div>

                <div>
                  <label className="text-[11px] font-bold text-slate-600 block mb-1">3. Authority Signature</label>
                  <select
                    value={selectedSigId}
                    onChange={(e) => {
                      const id = e.target.value;
                      setSelectedSigId(id);
                      const sig = signatures.find((s) => s.id === id);
                      if (sig) {
                        setFieldValues((prev) => ({
                          ...prev,
                          authorized_signatory_name: sig.signatory_name,
                          authorized_signatory_designation: sig.signatory_designation,
                          signatory_name: sig.signatory_name,
                          signatory_designation: sig.signatory_designation,
                        }));
                      }
                    }}
                    className="glass-input w-full px-3 py-2 rounded-xl text-xs"
                  >
                    <option value="">No signature image (blank space)</option>
                    {signatures.map((s) => (
                      <option key={s.id} value={s.id}>
                        {s.signatory_name} ({s.signatory_designation})
                      </option>
                    ))}
                  </select>
                </div>
              </div>

              {loadingPrefill ? (
                <div className="text-xs text-slate-400 py-4 text-center">Extracting employee profile details...</div>
              ) : prefillFields.length > 0 && (
                <div className="space-y-4 pt-2 border-t border-slate-200/70">
                  {/* Missing / Required Fields Not in Profile */}
                  {missingFields.length > 0 && (
                    <div className="p-4 rounded-xl bg-amber-50/70 border border-amber-200 space-y-2.5">
                      <div className="text-xs font-bold text-amber-900">
                        Details Not Found in Profile — Please Fill ({missingFields.length})
                      </div>
                      <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-2.5">
                        {missingFields.map((f) => (
                          <div key={f.key}>
                            <label className="text-[11px] font-semibold text-amber-900 block mb-0.5">{f.label}</label>
                            <input
                              type="text"
                              value={fieldValues[f.key] || ''}
                              onChange={(e) => setFieldValues((prev) => ({ ...prev, [f.key]: e.target.value }))}
                              placeholder={`Enter ${f.label}...`}
                              className="w-full px-2.5 py-1.5 rounded-lg bg-white border border-amber-300 text-xs"
                            />
                          </div>
                        ))}
                      </div>
                    </div>
                  )}

                  {/* Auto-Filled Profile Details (Editable) */}
                  {autoFilledFields.length > 0 && (
                    <div className="p-4 rounded-xl bg-emerald-50/50 border border-emerald-200 space-y-2.5">
                      <div className="text-xs font-bold text-emerald-900">
                        Auto-Extracted from Employee Profile &amp; Company Defaults ({autoFilledFields.length}) — Editable
                      </div>
                      <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-2.5">
                        {autoFilledFields.map((f) => (
                          <div key={f.key}>
                            <label className="text-[11px] font-semibold text-emerald-900 block mb-0.5">{f.label}</label>
                            <input
                              type="text"
                              value={fieldValues[f.key] || ''}
                              onChange={(e) => setFieldValues((prev) => ({ ...prev, [f.key]: e.target.value }))}
                              className="w-full px-2.5 py-1.5 rounded-lg bg-white border border-emerald-200 text-xs"
                            />
                          </div>
                        ))}
                      </div>
                    </div>
                  )}

                  <div className="flex justify-end">
                    <button
                      type="submit"
                      disabled={creatingDraft}
                      className="cursor-pointer px-5 py-2 rounded-xl text-xs font-bold bg-[#16194F] hover:bg-[#1E2568] disabled:opacity-40 text-white shadow-xs"
                    >
                      {creatingDraft ? 'Creating Draft...' : 'Create Draft & Preview Letter'}
                    </button>
                  </div>
                </div>
              )}
            </form>
          </div>

          {/* Generated Letters Table */}
          <div className="glass-panel rounded-2xl p-5 border border-white/80 overflow-x-auto">
            <div className="flex items-center justify-between mb-3">
              <h3 className="text-sm font-bold text-[#16194F]">Generated &amp; Issued Letters</h3>
              <button
                type="button"
                onClick={loadAll}
                className="cursor-pointer p-1.5 rounded-lg hover:bg-slate-100 text-slate-500"
                title="Refresh"
              >
                <RefreshCw className="w-4 h-4" />
              </button>
            </div>
            <table className="w-full text-left text-xs">
              <thead>
                <tr className="border-b border-slate-100 text-slate-400 font-semibold">
                  <th className="pb-2">Document #</th>
                  <th className="pb-2">Type</th>
                  <th className="pb-2">Recipient</th>
                  <th className="pb-2">Status</th>
                  <th className="pb-2 text-right">Actions</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-100">
                {letters.map((l) => (
                  <tr key={l.id} className="hover:bg-white/60">
                    <td className="py-2.5 font-mono font-bold text-slate-700">{l.document_number}</td>
                    <td className="py-2.5 font-semibold text-[#16194F]">{l.document_type.replace(/_/g, ' ')}</td>
                    <td className="py-2.5 text-slate-600">{l.recipient_name}</td>
                    <td className="py-2.5">
                      <span
                        className={`px-2 py-0.5 rounded-full text-[10px] font-bold ${
                          l.status === 'ISSUED'
                            ? 'bg-emerald-100 text-emerald-800'
                            : l.status === 'REVOKED'
                            ? 'bg-red-100 text-red-800'
                            : 'bg-amber-100 text-amber-800'
                        }`}
                      >
                        {l.status}
                      </span>
                    </td>
                    <td className="py-2.5 text-right space-x-1.5">
                      {l.status === 'DRAFT' && (
                        <>
                          <button
                            type="button"
                            disabled={loadingPreview}
                            onClick={() => handleOpenPreview(l.id)}
                            className="cursor-pointer inline-flex items-center gap-1 px-2.5 py-1 rounded-lg bg-indigo-50 hover:bg-indigo-100 text-indigo-800 border border-indigo-200 text-[11px] font-bold"
                          >
                            <Eye className="w-3 h-3" />
                            <span>View Draft</span>
                          </button>
                          <button
                            type="button"
                            disabled={issuingId === l.id}
                            onClick={() => handleApproveAndSend(l)}
                            className="cursor-pointer inline-flex items-center gap-1 px-2.5 py-1 rounded-lg bg-emerald-600 hover:bg-emerald-700 disabled:opacity-40 text-white text-[11px] font-bold"
                          >
                            <Send className="w-3 h-3" />
                            <span>Approve &amp; Send</span>
                          </button>
                        </>
                      )}
                      {l.status === 'ISSUED' && (
                        <>
                          <button
                            type="button"
                            onClick={() => handleOpenPreview(l.id)}
                            className="cursor-pointer inline-flex items-center gap-1 px-2.5 py-1 rounded-lg bg-slate-100 hover:bg-slate-200 text-slate-700 text-[11px] font-bold"
                          >
                            <Eye className="w-3 h-3" />
                            <span>View</span>
                          </button>
                          <button
                            type="button"
                            onClick={() => api.downloadHrLetter(l.id, `${l.document_number}.docx`)}
                            className="cursor-pointer inline-flex items-center gap-1 px-2.5 py-1 rounded-lg bg-sky-50 hover:bg-sky-100 text-sky-800 text-[11px] font-bold"
                          >
                            <Download className="w-3 h-3" />
                            <span>Download .docx</span>
                          </button>
                          <button
                            type="button"
                            onClick={async () => {
                              await api.revokeLetter(l.id, 'Revoked by HR');
                              await loadAll();
                            }}
                            className="cursor-pointer inline-flex items-center gap-1 px-2.5 py-1 rounded-lg bg-rose-50 hover:bg-rose-100 text-rose-700 text-[11px] font-bold"
                          >
                            <Ban className="w-3 h-3" />
                            <span>Revoke</span>
                          </button>
                        </>
                      )}
                      <button
                        type="button"
                        onClick={async () => {
                          if (!window.confirm(`Remove letter ${l.document_number} (${l.status})?`)) return;
                          try {
                            setError(null);
                            const res = await api.deleteLetter(l.id);
                            setNotice(res.message || 'Letter removed.');
                            await loadAll();
                          } catch (err: any) {
                            setError(err.message || 'Failed to remove letter');
                          }
                        }}
                        className="cursor-pointer inline-flex items-center gap-1 px-2.5 py-1 rounded-lg bg-red-50 hover:bg-red-100 border border-red-200 text-red-700 text-[11px] font-bold"
                      >
                        <span>Remove</span>
                      </button>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>
      )}

      {/* Uploaded Word Letterhead Template Preview Modal */}
      {tplPreviewData && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/50 backdrop-blur-xs p-4">
          <div className="bg-white w-full max-w-2xl rounded-2xl shadow-2xl border border-slate-200 overflow-hidden">
            <div className="px-5 py-4 bg-[#16194F] text-white flex items-center justify-between">
              <div>
                <h3 className="text-sm font-bold">
                  Template Preview — {tplPreviewData.name} (v{tplPreviewData.version})
                </h3>
                <p className="text-[11px] text-slate-300">
                  {tplPreviewData.document_type} · {tplPreviewData.target_audience} · {tplPreviewData.original_filename}
                </p>
              </div>
              <button
                type="button"
                onClick={() => setTplPreviewData(null)}
                className="cursor-pointer p-1 rounded-lg hover:bg-white/15"
              >
                <X className="w-4 h-4" />
              </button>
            </div>
            <div className="p-5 max-h-[60vh] overflow-y-auto space-y-3 bg-slate-50/60">
              {tplPreviewData.detected_placeholders?.length > 0 && (
                <div className="flex flex-wrap gap-1.5">
                  {tplPreviewData.detected_placeholders.map((ph: string) => (
                    <span key={ph} className="px-2 py-0.5 rounded-full bg-indigo-50 border border-indigo-200 text-indigo-800 font-mono text-[10px] font-semibold">
                      {`{{${ph}}}`}
                    </span>
                  ))}
                </div>
              )}
              <div className="bg-white border border-slate-200 rounded-xl p-5 shadow-xs space-y-2 text-xs text-slate-800 leading-relaxed">
                {tplPreviewData.preview_lines?.length > 0 ? (
                  tplPreviewData.preview_lines.map((line: string, idx: number) => (
                    <p key={idx} className={idx === 0 ? 'font-bold text-[#16194F] text-sm' : ''}>
                      {line}
                    </p>
                  ))
                ) : (
                  <p className="text-slate-400 italic">Blank company letterhead (header/footer only — built-in official letter body will be injected on generation).</p>
                )}
              </div>
            </div>
            <div className="px-5 py-3.5 bg-white border-t border-slate-200 flex items-center justify-end gap-2">
              <button
                type="button"
                onClick={() => api.downloadDocumentTemplate(tplPreviewData.id, tplPreviewData.original_filename)}
                className="cursor-pointer inline-flex items-center gap-1.5 px-3 py-2 rounded-xl bg-sky-50 hover:bg-sky-100 text-sky-800 border border-sky-200 text-xs font-bold"
              >
                <Download className="w-3.5 h-3.5" />
                <span>Download .docx</span>
              </button>
              <button
                type="button"
                onClick={() => setTplPreviewData(null)}
                className="cursor-pointer px-3 py-2 rounded-xl bg-slate-100 hover:bg-slate-200 text-slate-700 text-xs font-bold"
              >
                Close
              </button>
            </div>
          </div>
        </div>
      )}

      {/* Draft / Issued Letter Review Modal */}
      {previewData && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/50 backdrop-blur-xs p-4">
          <div className="bg-white w-full max-w-2xl rounded-2xl shadow-2xl border border-slate-200 overflow-hidden">
            <div className="px-5 py-4 bg-[#16194F] text-white flex items-center justify-between">
              <div>
                <h3 className="text-sm font-bold">
                  {previewData.status === 'DRAFT' ? 'Review Letter Draft Before Sending' : 'Official Letter Preview'} — {previewData.document_number}
                </h3>
                <p className="text-[11px] text-slate-300">
                  {previewData.document_type.replace(/_/g, ' ')} · Recipient: {previewData.recipient_name} · Letterhead: {previewData.template_name}
                </p>
              </div>
              <button
                type="button"
                onClick={() => setPreviewData(null)}
                className="cursor-pointer p-1 rounded-lg hover:bg-white/10"
              >
                <X className="w-4 h-4" />
              </button>
            </div>
            <div className="p-5 space-y-4 max-h-[65vh] overflow-y-auto">
              <div className="p-4 rounded-xl bg-slate-50 border border-slate-200 space-y-2 text-xs text-slate-800 whitespace-pre-wrap leading-relaxed font-serif">
                {previewData.rendered_lines && previewData.rendered_lines.length > 0 ? (
                  previewData.rendered_lines.map((line: string, idx: number) => (
                    <p key={idx}>{line}</p>
                  ))
                ) : (
                  <p className="text-slate-400 italic">Download the Word (.docx) file below to inspect full letterhead graphics.</p>
                )}
              </div>
            </div>
            <div className="px-5 py-3.5 bg-slate-50 border-t border-slate-200 flex flex-wrap items-center justify-between gap-2">
              <button
                type="button"
                onClick={() =>
                  previewData.status === 'ISSUED'
                    ? api.downloadHrLetter(previewData.id, `${previewData.document_number}.docx`)
                    : api.downloadHrLetterDraftPreview(previewData.id, `DRAFT_${previewData.document_number}.docx`)
                }
                className="cursor-pointer inline-flex items-center gap-1.5 px-3 py-1.5 rounded-xl bg-white hover:bg-slate-100 text-slate-700 border border-slate-300 text-xs font-bold"
              >
                <Download className="w-3.5 h-3.5" />
                <span>{previewData.status === 'DRAFT' ? 'Download Draft Word (.docx)' : 'Download Issued Word (.docx)'}</span>
              </button>
              <div className="flex items-center gap-2">
                <button
                  type="button"
                  onClick={() => setPreviewData(null)}
                  className="cursor-pointer px-3 py-1.5 rounded-xl text-xs font-bold text-slate-600 hover:bg-slate-200"
                >
                  Close
                </button>
                {previewData.status === 'DRAFT' && (
                  <button
                    type="button"
                    disabled={issuingId === previewData.id}
                    onClick={() => handleApproveAndSend(previewData)}
                    className="cursor-pointer inline-flex items-center gap-1.5 px-4 py-1.5 rounded-xl bg-emerald-600 hover:bg-emerald-700 disabled:opacity-40 text-white text-xs font-bold shadow-xs"
                  >
                    <Send className="w-3.5 h-3.5" />
                    <span>{issuingId === previewData.id ? 'Sending...' : 'Approve & Send to Employee'}</span>
                  </button>
                )}
              </div>
            </div>
          </div>
        </div>
      )}
    </div>
  );
};
